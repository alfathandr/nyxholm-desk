package ghx

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/events"
)

// Base is the production API root.
const Base = "https://api.github.com"

// Errors.
var (
	ErrNotFound   = errors.New("ghx: token not found")
	ErrBadToken   = errors.New("ghx: github rejected the token")
	ErrNotAllowed = errors.New("ghx: call is not allowed")
	ErrUpstream   = errors.New("ghx: github unavailable")
	ErrSignature  = errors.New("ghx: bad webhook signature")
)

const maxBody = 1 << 20

// Notifier raises in-app alerts.
type Notifier interface {
	Notify(ctx context.Context, kind, severity, title, body, ref string)
}

// Service stores tokens and proxies allowlisted calls.
type Service struct {
	DB   *sql.DB
	Env  *crypto.Envelope
	HTTP *http.Client // api.github.com
	Pub  *http.Client // signed log download URLs (any public host, no credentials)
	Hub  *events.Hub
	Log  *slog.Logger
	Now  func() time.Time
	Base string
	// InsecureLogURLs permits http log download URLs (tests and the e2e fake only).
	InsecureLogURLs bool
}

// New returns a Service.
func New(db *sql.DB, env *crypto.Envelope, api, pub *http.Client, hub *events.Hub, log *slog.Logger) *Service {
	return &Service{DB: db, Env: env, HTTP: api, Pub: pub, Hub: hub, Log: log, Now: time.Now, Base: Base}
}

func aad(id string) []byte { return []byte("gh:" + id) }

// Token is a stored token without its secret.
type Token struct {
	ID        string `json:"id"`
	Label     string `json:"label"`
	Login     string `json:"login"`
	CreatedAt int64  `json:"createdAt"`
}

func (s *Service) call(ctx context.Context, token, method, path, rawQuery string, body []byte, ctype string, noRedirect bool) (int, []byte, http.Header, error) {
	u := strings.TrimRight(s.Base, "/") + (&url.URL{Path: path}).EscapedPath() // file names may contain spaces or non-ASCII
	if rawQuery != "" {
		u += "?" + rawQuery
	}
	var rd io.Reader
	if len(body) > 0 {
		rd = bytes.NewReader(body)
	}
	req, err := http.NewRequestWithContext(ctx, method, u, rd)
	if err != nil {
		return 0, nil, nil, err
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Accept", "application/vnd.github+json")
	req.Header.Set("X-GitHub-Api-Version", "2022-11-28")
	req.Header.Set("User-Agent", "nyxholm")
	if ctype != "" {
		req.Header.Set("Content-Type", ctype)
	}
	c := s.HTTP
	if noRedirect {
		cc := *s.HTTP
		cc.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
		c = &cc
	}
	resp, err := c.Do(req) // #nosec G704 -- base is api.github.com (egress allowlist), path matches the allowlist
	if err != nil {
		return 0, nil, nil, fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	defer func() { _ = resp.Body.Close() }()
	b, err := io.ReadAll(io.LimitReader(resp.Body, 16<<20))
	if err != nil {
		return 0, nil, nil, ErrUpstream
	}
	return resp.StatusCode, b, resp.Header, nil
}

// Add verifies a token (GET /user) and stores it sealed (GH-01). Several tokens are allowed (personal / organisation).
func (s *Service) Add(ctx context.Context, label, token string) (Token, error) {
	label, token = strings.TrimSpace(label), strings.TrimSpace(token)
	if label == "" || len(label) > 80 || len(token) < 20 || len(token) > 300 {
		return Token{}, ErrBadToken
	}
	code, b, _, err := s.call(ctx, token, http.MethodGet, "/user", "", nil, "", false)
	if err != nil {
		return Token{}, err
	}
	if code == http.StatusUnauthorized || code == http.StatusForbidden {
		return Token{}, ErrBadToken
	}
	if code != 200 {
		return Token{}, ErrUpstream
	}
	var u struct {
		Login string `json:"login"`
	}
	_ = json.Unmarshal(b, &u)
	id := uuid.NewString()
	enc, err := s.Env.Seal([]byte(token), aad(id))
	if err != nil {
		return Token{}, err
	}
	now := s.Now().Unix()
	if _, err := s.DB.ExecContext(ctx, `INSERT INTO gh_tokens(id,label,login,enc_token,created_at) VALUES(?,?,?,?,?)`, id, label, u.Login, enc, now); err != nil {
		return Token{}, err
	}
	return Token{ID: id, Label: label, Login: u.Login, CreatedAt: now}, nil
}

// List returns stored tokens without secrets.
func (s *Service) List(ctx context.Context) ([]Token, error) {
	rows, err := s.DB.QueryContext(ctx, `SELECT id,label,login,created_at FROM gh_tokens ORDER BY created_at, id`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []Token{}
	for rows.Next() {
		var t Token
		if err := rows.Scan(&t.ID, &t.Label, &t.Login, &t.CreatedAt); err != nil {
			return nil, err
		}
		out = append(out, t)
	}
	return out, rows.Err()
}

// Delete removes a token and the repos it watched.
func (s *Service) Delete(ctx context.Context, id string) error {
	res, err := s.DB.ExecContext(ctx, `DELETE FROM gh_tokens WHERE id=?`, id)
	if err != nil {
		return err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return ErrNotFound
	}
	_, _ = s.DB.ExecContext(ctx, `DELETE FROM gh_watch WHERE token_id=?`, id)
	return nil
}

func (s *Service) token(ctx context.Context, id string) (string, error) {
	var enc []byte
	err := s.DB.QueryRowContext(ctx, `SELECT enc_token FROM gh_tokens WHERE id=?`, id).Scan(&enc)
	if errors.Is(err, sql.ErrNoRows) {
		return "", ErrNotFound
	}
	if err != nil {
		return "", err
	}
	t, err := s.Env.Open(enc, aad(id))
	return string(t), err
}

// Proxy forwards one allowlisted call. Job logs (a redirect to a signed URL) are followed without credentials and returned as text.
func (s *Service) Proxy(ctx context.Context, tokenID, method, path, rawQuery string, body []byte, ctype string) (int, []byte, string, error) {
	if !Allowed(method, path) || len(body) > maxBody || strings.ContainsAny(rawQuery, "\r\n") {
		return 0, nil, "", ErrNotAllowed
	}
	if _, err := url.ParseQuery(rawQuery); err != nil {
		return 0, nil, "", ErrNotAllowed
	}
	tok, err := s.token(ctx, tokenID)
	if err != nil {
		return 0, nil, "", err
	}
	code, out, hdr, err := s.call(ctx, tok, method, path, rawQuery, body, ctype, IsLogs(path))
	if err != nil {
		return 0, nil, "", err
	}
	if IsLogs(path) && (code == http.StatusFound || code == http.StatusMovedPermanently || code == http.StatusTemporaryRedirect) {
		loc := hdr.Get("Location")
		u, perr := url.Parse(loc)
		if perr != nil || (u.Scheme != "https" && !(s.InsecureLogURLs && u.Scheme == "http")) {
			return 0, nil, "", ErrUpstream
		}
		req, rerr := http.NewRequestWithContext(ctx, http.MethodGet, u.String(), nil)
		if rerr != nil {
			return 0, nil, "", ErrUpstream
		}
		resp, derr := s.Pub.Do(req) // #nosec G704 -- signed GitHub log URL; public hosts only, no credentials sent
		if derr != nil {
			return 0, nil, "", ErrUpstream
		}
		defer func() { _ = resp.Body.Close() }()
		b, _ := io.ReadAll(io.LimitReader(resp.Body, 8<<20))
		return resp.StatusCode, b, "text/plain; charset=utf-8", nil
	}
	return code, out, hdr.Get("Content-Type"), nil
}

// ---- Webhook (GH-05) ----

// Secret returns (creating it on first use) the HMAC secret shown once to the owner for the GitHub webhook settings.
func (s *Service) Secret(ctx context.Context) (string, error) {
	var enc []byte
	err := s.DB.QueryRowContext(ctx, `SELECT enc_secret FROM gh_secret WHERE id='main'`).Scan(&enc)
	if err == nil {
		b, err := s.Env.Open(enc, aad("secret"))
		return string(b), err
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return "", err
	}
	raw := make([]byte, 32)
	if _, err := rand.Read(raw); err != nil {
		return "", err
	}
	sec := hex.EncodeToString(raw)
	enc, err = s.Env.Seal([]byte(sec), aad("secret"))
	if err != nil {
		return "", err
	}
	if _, err := s.DB.ExecContext(ctx, `INSERT OR IGNORE INTO gh_secret(id,enc_secret) VALUES('main',?)`, enc); err != nil {
		return "", err
	}
	return s.Secret(ctx)
}

// Verify checks X-Hub-Signature-256 ("sha256=<hex>") in constant time.
func (s *Service) Verify(ctx context.Context, body []byte, sig string) error {
	var enc []byte
	if s.DB.QueryRowContext(ctx, `SELECT enc_secret FROM gh_secret WHERE id='main'`).Scan(&enc) != nil {
		return ErrSignature
	}
	sec, err := s.Env.Open(enc, aad("secret"))
	if err != nil {
		return ErrSignature
	}
	got, err := hex.DecodeString(strings.TrimPrefix(strings.TrimSpace(sig), "sha256="))
	if err != nil {
		return ErrSignature
	}
	m := hmac.New(sha256.New, sec)
	m.Write(body)
	if !hmac.Equal(m.Sum(nil), got) {
		return ErrSignature
	}
	return nil
}

// Ingest handles a verified delivery: the browser is told (SSE) and a failed workflow run on the default branch raises an alert.
func (s *Service) Ingest(ctx context.Context, event string, body []byte, n Notifier) {
	if s.Hub != nil {
		b, _ := json.Marshal(map[string]any{"event": event, "payload": json.RawMessage(body)})
		s.Hub.Publish("gh", b)
	}
	if event != "workflow_run" || n == nil {
		return
	}
	var p struct {
		Action      string `json:"action"`
		WorkflowRun struct {
			ID         int64  `json:"id"`
			Name       string `json:"name"`
			Conclusion string `json:"conclusion"`
			Branch     string `json:"head_branch"`
			HTMLURL    string `json:"html_url"`
		} `json:"workflow_run"`
		Repository struct {
			FullName      string `json:"full_name"`
			DefaultBranch string `json:"default_branch"`
		} `json:"repository"`
	}
	if json.Unmarshal(body, &p) != nil || p.Action != "completed" || p.WorkflowRun.Conclusion != "failure" || p.WorkflowRun.Branch != p.Repository.DefaultBranch {
		return
	}
	s.alert(ctx, n, p.Repository.FullName, p.WorkflowRun.ID, p.WorkflowRun.Name, p.WorkflowRun.Branch)
}

func (s *Service) alert(ctx context.Context, n Notifier, repo string, run int64, wf, branch string) {
	k := fmt.Sprintf("%s#%d", repo, run)
	res, err := s.DB.ExecContext(ctx, `INSERT OR IGNORE INTO gh_alerts(k,at) VALUES(?,?)`, k, s.Now().Unix())
	if err != nil {
		return
	}
	if c, _ := res.RowsAffected(); c == 0 {
		return
	}
	n.Notify(ctx, "github.workflow", "danger", "Workflow failed", fmt.Sprintf("%s: %s failed on %s.", repo, wf, branch), "/github")
}

// ---- Watch / polling fallback (GH-05) ----

// SetWatch replaces the watched repos of a token (the favourites the UI cares about).
func (s *Service) SetWatch(ctx context.Context, tokenID string, repos []string) error {
	if _, err := s.token(ctx, tokenID); err != nil {
		return err
	}
	tx, err := s.DB.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	if _, err := tx.ExecContext(ctx, `DELETE FROM gh_watch WHERE token_id=?`, tokenID); err != nil {
		return err
	}
	for i, rp := range repos {
		if i >= 50 || !validRepo(rp) {
			continue
		}
		if _, err := tx.ExecContext(ctx, `INSERT OR IGNORE INTO gh_watch(token_id,repo) VALUES(?,?)`, tokenID, rp); err != nil {
			return err
		}
	}
	return tx.Commit()
}

// Watch returns the saved favourites for one connection.
func (s *Service) Watch(ctx context.Context, tokenID string) ([]string, error) {
	if _, err := s.token(ctx, tokenID); err != nil {
		return nil, err
	}
	rows, err := s.DB.QueryContext(ctx, `SELECT repo FROM gh_watch WHERE token_id=? ORDER BY repo`, tokenID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	repos := []string{}
	for rows.Next() {
		var repo string
		if err := rows.Scan(&repo); err != nil {
			return nil, err
		}
		repos = append(repos, repo)
	}
	return repos, rows.Err()
}

// ToggleWatch modifies one favourite without replacing changes made from other tabs.
func (s *Service) ToggleWatch(ctx context.Context, tokenID, repo string, enabled bool) error {
	if !validRepo(repo) {
		return ErrNotAllowed
	}
	if _, err := s.token(ctx, tokenID); err != nil {
		return err
	}
	if enabled {
		_, err := s.DB.ExecContext(ctx, `INSERT OR IGNORE INTO gh_watch(token_id,repo) VALUES(?,?)`, tokenID, repo)
		return err
	}
	_, err := s.DB.ExecContext(ctx, `DELETE FROM gh_watch WHERE token_id=? AND repo=?`, tokenID, repo)
	return err
}

func validRepo(s string) bool { return Allowed(http.MethodGet, "/repos/"+s) }

// Poll checks the latest run of each watched repo's default branch and alerts on a new failure (backup for missed webhooks).
func (s *Service) Poll(ctx context.Context, n Notifier) {
	rows, err := s.DB.QueryContext(ctx, `SELECT token_id,repo FROM gh_watch`)
	if err != nil {
		return
	}
	type w struct{ tok, repo string }
	var list []w
	for rows.Next() {
		var x w
		if rows.Scan(&x.tok, &x.repo) == nil {
			list = append(list, x)
		}
	}
	_ = rows.Close()
	for _, x := range list {
		tok, err := s.token(ctx, x.tok)
		if err != nil {
			continue
		}
		code, b, _, err := s.call(ctx, tok, http.MethodGet, "/repos/"+x.repo, "", nil, "", false)
		if err != nil || code != 200 {
			continue
		}
		var rp struct {
			DefaultBranch string `json:"default_branch"`
		}
		_ = json.Unmarshal(b, &rp)
		code, b, _, err = s.call(ctx, tok, http.MethodGet, "/repos/"+x.repo+"/actions/runs", "per_page=1&branch="+url.QueryEscape(rp.DefaultBranch), nil, "", false)
		if err != nil || code != 200 {
			continue
		}
		var runs struct {
			Runs []struct {
				ID         int64  `json:"id"`
				Name       string `json:"name"`
				Status     string `json:"status"`
				Conclusion string `json:"conclusion"`
				Branch     string `json:"head_branch"`
			} `json:"workflow_runs"`
		}
		if json.Unmarshal(b, &runs) != nil || len(runs.Runs) == 0 {
			continue
		}
		r0 := runs.Runs[0]
		if r0.Status == "completed" && r0.Conclusion == "failure" {
			s.alert(ctx, n, x.repo, r0.ID, r0.Name, r0.Branch)
		}
	}
}

// Run polls every five minutes until ctx ends.
func (s *Service) Run(ctx context.Context, n Notifier) {
	t := time.NewTicker(5 * time.Minute)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			s.Poll(ctx, n)
		}
	}
}

// Prune removes old alert dedupe rows.
func (s *Service) Prune(ctx context.Context) {
	_, _ = s.DB.ExecContext(ctx, `DELETE FROM gh_alerts WHERE at < ?`, s.Now().Add(-30*24*time.Hour).Unix())
}
