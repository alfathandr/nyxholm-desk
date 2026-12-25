// Package googlefake is an in-process fake of the Google endpoints the gateway uses (OAuth token and
// revoke, plus the Drive v3 appDataFolder calls). It lets integration tests exercise the real OAuth2
// transport and Drive client end to end without network access.
package googlefake

import (
	"context"
	"encoding/json"
	"io"
	"mime"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"testing"
)

const vaultName = "vault.v1.enc"

// Server is the fake.
type Server struct {
	*httptest.Server
	mu sync.Mutex

	// Knobs.
	IDEmail      string // email in the (fake) ID token
	Scope        string
	RefreshToken string // returned on code exchange ("" = none)
	RevokeGrant  bool   // token endpoint answers invalid_grant (simulates a revoked grant)

	// Observations.
	Revoked     []string
	Refreshes   int
	DriveCalls  int
	FileData    []byte
	FileVersion int64
	fileExists  bool
	Parents     []string
	LastQuery   string
	AccessToken string

	// Other holds app-owned files by name (e.g. "audit/2026-11.jsonl"); the vault file is FileData.
	Other map[string][]byte

	// PerAccount issues access tokens per Google account ("ya29.<email>") so several accounts can be linked (Mail).
	PerAccount bool
	// APICalls lists "METHOD path" for the Calendar/Tasks/Gmail/People/Drive-files fakes; Sent holds sent mail.
	APICalls []string
	Sent     []SentMail
	apis     *apiState
	grant    string // scopes requested at the last /auth step (granted at the next code exchange)
}

// New starts the fake for a test and stops it when the test ends.
func New(t *testing.T) *Server {
	t.Helper()
	s := NewServer()
	t.Cleanup(s.Close)
	return s
}

// NewServer starts the fake (used by the local end-to-end server and tests). Call Close when done.
func NewServer() *Server {
	// #nosec G101 -- fake tokens for tests, not credentials
	s := &Server{
		IDEmail: "alfathandr@gmail.com", Scope: "openid email profile https://www.googleapis.com/auth/drive.appdata",
		RefreshToken: "1//the-refresh-token", AccessToken: "ya29.fake-access",
		Other: map[string][]byte{},
	}
	s.Server = httptest.NewServer(http.HandlerFunc(s.serve))
	return s
}

// TokenEndpoint returns the URL for oauth2.Endpoint.TokenURL.
func (s *Server) TokenEndpoint() string { return s.URL + "/token" }

// AuthEndpoint returns the URL for oauth2.Endpoint.AuthURL.
func (s *Server) AuthEndpoint() string { return s.URL + "/auth" }

// RevokeEndpoint returns the revoke URL.
func (s *Server) RevokeEndpoint() string { return s.URL + "/revoke" }

// Exists reports whether the vault file exists in the fake appDataFolder.
func (s *Server) Exists() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.fileExists
}

func (s *Server) serve(w http.ResponseWriter, r *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	_ = r.ParseForm()
	path := r.URL.Path
	switch {
	case path == "/token":
		if s.RevokeGrant || r.PostForm.Get("code") == "bad-grant" {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"error":"invalid_grant","error_description":"Token has been expired or revoked."}`))
			return
		}
		resp := map[string]any{"access_token": s.AccessToken, "token_type": "Bearer", "expires_in": 3600}
		if r.PostForm.Get("grant_type") == "authorization_code" {
			resp["scope"] = s.Scope
			if s.grant != "" {
				resp["scope"] = s.grant
			}
			resp["id_token"] = "id-token-for-" + s.IDEmail
			if s.RefreshToken != "" {
				resp["refresh_token"] = s.RefreshToken
				if s.PerAccount {
					resp["refresh_token"] = "1//rt:" + s.IDEmail
					resp["access_token"] = "ya29." + s.IDEmail
				}
			}
		} else {
			s.Refreshes++
			if rt := r.PostForm.Get("refresh_token"); s.PerAccount && strings.HasPrefix(rt, "1//rt:") {
				resp["access_token"] = "ya29." + strings.TrimPrefix(rt, "1//rt:")
			}
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(resp)
		return
	case path == "/auth":
		// Auto-consent: bounce straight back to the redirect URI with a code and the original state.
		q := r.URL.Query()
		s.grant = q.Get("scope")
		back, err := url.Parse(q.Get("redirect_uri"))
		if err != nil || back.Host == "" {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		bq := back.Query()
		bq.Set("code", "good")
		bq.Set("state", q.Get("state"))
		back.RawQuery = bq.Encode()
		http.Redirect(w, r, back.String(), http.StatusFound) // #nosec G710 -- test fake, auto-consent
		return
	case strings.HasPrefix(path, "/hibp/range/"):
		// k-anonymity range with no matches (e2e): the "breach" list is empty.
		_, _ = w.Write([]byte("0018A45C4D1DEF81644B54AB7F969B88D65:1\r\n"))
		return
	case path == "/revoke":
		s.Revoked = append(s.Revoked, r.PostForm.Get("token"))
		return
	}
	if s.serveAPI(w, r) {
		return
	}
	// Drive: every call must carry the access token obtained through the refresh flow.
	s.DriveCalls++
	if tok := r.Header.Get("Authorization"); tok != "Bearer "+s.AccessToken && !(s.PerAccount && strings.HasPrefix(tok, "Bearer ya29.")) {
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = w.Write([]byte(`{"error":{"code":401,"message":"Invalid Credentials"}}`))
		return
	}
	w.Header().Set("Content-Type", "application/json")
	switch {
	case r.Method == http.MethodGet && strings.HasSuffix(path, "/files"):
		q := r.URL.Query().Get("q")
		s.LastQuery = r.URL.Query().Get("spaces") + "|" + q
		files := []map[string]any{}
		if s.fileExists && strings.Contains(q, "name = '"+vaultName+"'") {
			files = append(files, map[string]any{"id": "vault-file", "version": strconv.FormatInt(s.FileVersion, 10), "size": strconv.Itoa(len(s.FileData))})
		}
		for name, data := range s.Other {
			if i := strings.Index(q, "name contains '"); i >= 0 && strings.HasPrefix(name, strings.SplitN(q[i+len("name contains '"):], "'", 2)[0]) {
				files = append(files, map[string]any{"id": "file:" + name, "name": name, "version": "1", "size": strconv.Itoa(len(data))})
			}
			if strings.Contains(q, "name = '"+name+"'") {
				files = append(files, map[string]any{"id": "file:" + name, "version": "1", "size": strconv.Itoa(len(data))})
			}
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"files": files})
	case r.Method == http.MethodGet && r.URL.Query().Get("alt") == "media":
		id := fileID(path)
		switch {
		case id == "vault-file" && s.fileExists:
			_, _ = w.Write(s.FileData)
		case strings.HasPrefix(id, "file:"):
			_, _ = w.Write(s.Other[strings.TrimPrefix(id, "file:")])
		default:
			w.WriteHeader(404)
		}
	case r.Method == http.MethodPost && strings.Contains(path, "/upload/"):
		meta, data := multipartBody(r)
		name, _ := meta["name"].(string)
		if name == vaultName {
			s.fileExists, s.FileData, s.FileVersion = true, data, 1
			if p, ok := meta["parents"].([]any); ok {
				for _, x := range p {
					s.Parents = append(s.Parents, x.(string))
				}
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"id": "vault-file", "version": "1", "size": strconv.Itoa(len(data))})
			return
		}
		s.Other[name] = data
		_ = json.NewEncoder(w).Encode(map[string]any{"id": "file:" + name, "version": "1", "size": strconv.Itoa(len(data))})
	case r.Method == http.MethodPatch && strings.Contains(path, "/upload/"):
		id := fileID(path)
		_, data := multipartBody(r)
		if strings.HasPrefix(id, "file:") {
			s.Other[strings.TrimPrefix(id, "file:")] = data
			_ = json.NewEncoder(w).Encode(map[string]any{"id": id, "version": "2", "size": strconv.Itoa(len(data))})
			return
		}
		s.FileData, s.FileVersion = data, s.FileVersion+1
		_ = json.NewEncoder(w).Encode(map[string]any{"id": "vault-file", "version": strconv.FormatInt(s.FileVersion, 10), "size": strconv.Itoa(len(data))})
	case r.Method == http.MethodDelete:
		id := fileID(path)
		if strings.HasPrefix(id, "file:") {
			delete(s.Other, strings.TrimPrefix(id, "file:"))
		}
		w.WriteHeader(http.StatusNoContent)
	default:
		w.WriteHeader(http.StatusBadRequest)
	}
}

func multipartBody(r *http.Request) (map[string]any, []byte) {
	_, params, _ := mime.ParseMediaType(r.Header.Get("Content-Type"))
	mr := multipart.NewReader(r.Body, params["boundary"])
	var meta map[string]any
	var data []byte
	for i := 0; ; i++ {
		p, err := mr.NextPart()
		if err != nil {
			break
		}
		b, _ := io.ReadAll(p)
		if i == 0 {
			_ = json.Unmarshal(b, &meta)
		} else {
			data = b
		}
	}
	return meta, data
}

// Verifier is an IDTokenVerifier that understands the fake's "id-token-for-<email>" tokens.
type Verifier struct{ Verified bool }

// Verify implements googleauth.IDTokenVerifier.
func (v Verifier) Verify(_ context.Context, raw, _ string) (string, bool, error) {
	return strings.TrimPrefix(raw, "id-token-for-"), v.Verified, nil
}

// WipeVault deletes the vault file from the fake Drive (simulates Drive data loss; R2 backups remain).
func (s *Server) WipeVault() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.fileExists, s.FileData, s.FileVersion = false, nil, 0
}

// fileID is the last path segment after "/files/", which may itself contain slashes (e.g. "file:audit/2026-11.jsonl").
func fileID(path string) string {
	if i := strings.LastIndex(path, "/files/"); i >= 0 {
		return path[i+len("/files/"):]
	}
	return path[strings.LastIndex(path, "/")+1:]
}
