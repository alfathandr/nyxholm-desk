// Package outlookx implements Microsoft Outlook / Microsoft 365 Mail integration via
// Microsoft Graph API v1.0 and OAuth 2.0 Authorization Code + PKCE.
package outlookx

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/integrations"
)

// Default endpoints for Microsoft identity platform and Graph API v1.0.
const (
	DefaultAuthBase  = "https://login.microsoftonline.com"
	DefaultGraphBase = "https://graph.microsoft.com/v1.0"
	DefaultTenant    = "common"

	kvConfigKey    = "outlook_oauth_config"
	configAAD      = "mail:outlook:oauth_config"
	maxPendingAuth = 64
	pendingTTL     = 10 * time.Minute
	folderCacheTTL = 5 * time.Minute
	maxGraphResp   = 20 << 20
)

// Scopes requested for Outlook Mail (delegated permissions, personal + Microsoft 365).
var Scopes = []string{
	"offline_access",
	"openid",
	"profile",
	"email",
	"User.Read",
	"Mail.ReadWrite",
	"Mail.Send",
	"Contacts.Read",
}

// Errors returned by Service.
var (
	ErrUnconfigured = errors.New("outlookx: microsoft oauth is not configured")
	ErrInvalid      = errors.New("outlookx: invalid request")
	ErrNotFound     = errors.New("outlookx: not found")
	ErrState        = errors.New("outlookx: invalid or expired oauth state")
	ErrExchange     = errors.New("outlookx: token exchange failed")
	ErrNoRefresh    = errors.New("outlookx: no refresh token returned")
	ErrReconnect    = errors.New("outlookx: reconnect required")
	ErrRateLimited  = errors.New("outlookx: too many pending authorizations")
	ErrUpstream     = errors.New("outlookx: microsoft graph error")
)

var validTenantRe = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$`)

// OAuthConfig holds the app registration credentials.
type OAuthConfig struct {
	ClientID     string `json:"clientId"`
	ClientSecret string `json:"clientSecret,omitempty"`
	Tenant       string `json:"tenant"`
}

// ConfigStatus is the safe view of Microsoft OAuth configuration sent to the browser.
type ConfigStatus struct {
	Configured  bool   `json:"configured"`
	Source      string `json:"source"` // "saved", "env", or "none"
	ClientID    string `json:"clientId,omitempty"`
	HasSecret   bool   `json:"hasSecret"`
	Tenant      string `json:"tenant"`
	RedirectURL string `json:"redirectUrl"`
}

// SaveConfigInput updates the KEK-encrypted Microsoft OAuth app config stored in mail_kv.
type SaveConfigInput struct {
	ClientID     string `json:"clientId"`
	ClientSecret string `json:"clientSecret,omitempty"`
	ClearSecret  bool   `json:"clearSecret,omitempty"`
	Tenant       string `json:"tenant,omitempty"`
}

type pendingAuth struct {
	verifier string
	tenant   string
	expires  time.Time
}

type cachedToken struct {
	access string
	expiry time.Time
}

type folderCacheEntry struct {
	idToSys map[string]string
	sysToID map[string]string
	expiry  time.Time
}

type accountSecret struct {
	RefreshToken string `json:"refresh_token"`
	Tenant       string `json:"tenant,omitempty"`
}

// Service manages Microsoft OAuth 2.0 + Graph Mail API calls.
type Service struct {
	DB          *sql.DB
	Env         *crypto.Envelope
	Ints        *integrations.Service
	HTTP        *http.Client
	RedirectURL string
	// Env fallbacks (used when no DB config is saved).
	EnvClientID     string
	EnvClientSecret string
	EnvTenant       string
	// Overridable bases for tests.
	AuthBase  string
	GraphBase string
	Now       func() time.Time

	mu      sync.Mutex
	pending map[string]pendingAuth
	tokens  map[string]cachedToken
	folders map[string]folderCacheEntry
}

// New constructs an outlookx Service.
func New(db *sql.DB, env *crypto.Envelope, ints *integrations.Service, hc *http.Client, redirectURL string) *Service {
	return &Service{
		DB:          db,
		Env:         env,
		Ints:        ints,
		HTTP:        hc,
		RedirectURL: redirectURL,
		EnvTenant:   DefaultTenant,
		AuthBase:    DefaultAuthBase,
		GraphBase:   DefaultGraphBase,
		Now:         time.Now,
		pending:     map[string]pendingAuth{},
		tokens:      map[string]cachedToken{},
		folders:     map[string]folderCacheEntry{},
	}
}

func (s *Service) clock() time.Time {
	if s.Now != nil {
		return s.Now()
	}
	return time.Now()
}

func (s *Service) authBase() string {
	if s.AuthBase != "" {
		return strings.TrimRight(s.AuthBase, "/")
	}
	return DefaultAuthBase
}

func (s *Service) graphBase() string {
	if s.GraphBase != "" {
		return strings.TrimRight(s.GraphBase, "/")
	}
	return DefaultGraphBase
}

func normalizeTenant(t string) (string, error) {
	t = strings.TrimSpace(t)
	if t == "" {
		return DefaultTenant, nil
	}
	if !validTenantRe.MatchString(t) {
		return "", ErrInvalid
	}
	return t, nil
}

// ---------------------------------------------------------------------------------------------------------------- config

func (s *Service) loadDBConfig(ctx context.Context) (*OAuthConfig, error) {
	var raw string
	err := s.DB.QueryRowContext(ctx, `SELECT v FROM mail_kv WHERE k=?`, kvConfigKey).Scan(&raw)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	blob, err := base64.StdEncoding.DecodeString(strings.TrimSpace(raw))
	if err != nil {
		return nil, err
	}
	plain, err := s.Env.Open(blob, []byte(configAAD))
	if err != nil {
		return nil, err
	}
	var cfg OAuthConfig
	if err := json.Unmarshal(plain, &cfg); err != nil {
		return nil, err
	}
	if cfg.Tenant == "" {
		cfg.Tenant = DefaultTenant
	}
	return &cfg, nil
}

func (s *Service) activeConfig(ctx context.Context) (*OAuthConfig, string, error) {
	if dbCfg, err := s.loadDBConfig(ctx); err == nil && dbCfg != nil && dbCfg.ClientID != "" {
		return dbCfg, "saved", nil
	}
	if strings.TrimSpace(s.EnvClientID) != "" {
		t, err := normalizeTenant(s.EnvTenant)
		if err != nil {
			t = DefaultTenant
		}
		return &OAuthConfig{
			ClientID:     strings.TrimSpace(s.EnvClientID),
			ClientSecret: strings.TrimSpace(s.EnvClientSecret),
			Tenant:       t,
		}, "env", nil
	}
	return nil, "none", nil
}

// ConfigStatus returns the non-secret view of Microsoft OAuth configuration.
func (s *Service) ConfigStatus(ctx context.Context) ConfigStatus {
	cfg, src, _ := s.activeConfig(ctx)
	out := ConfigStatus{
		Configured:  cfg != nil && cfg.ClientID != "",
		Source:      src,
		Tenant:      DefaultTenant,
		RedirectURL: s.RedirectURL,
	}
	if cfg != nil {
		out.ClientID = cfg.ClientID
		out.HasSecret = cfg.ClientSecret != ""
		out.Tenant = cfg.Tenant
	}
	return out
}

// SaveConfig validates and stores Microsoft OAuth app configuration KEK-encrypted in mail_kv.
func (s *Service) SaveConfig(ctx context.Context, in SaveConfigInput) (ConfigStatus, error) {
	cid := strings.TrimSpace(in.ClientID)
	if cid == "" || len(cid) > 128 || strings.ContainsAny(cid, " \t\r\n") {
		return ConfigStatus{}, ErrInvalid
	}
	tenant, err := normalizeTenant(in.Tenant)
	if err != nil {
		return ConfigStatus{}, ErrInvalid
	}
	secret := strings.TrimSpace(in.ClientSecret)
	if len(secret) > 256 {
		return ConfigStatus{}, ErrInvalid
	}
	if secret == "" && !in.ClearSecret {
		if prev, err := s.loadDBConfig(ctx); err == nil && prev != nil {
			secret = prev.ClientSecret
		}
	}
	cfg := OAuthConfig{ClientID: cid, ClientSecret: secret, Tenant: tenant}
	plain, err := json.Marshal(cfg) // #nosec G117 -- sealed with configAAD before persistence.
	if err != nil {
		return ConfigStatus{}, err
	}
	blob, err := s.Env.Seal(plain, []byte(configAAD))
	if err != nil {
		return ConfigStatus{}, err
	}
	enc := base64.StdEncoding.EncodeToString(blob)
	if _, err := s.DB.ExecContext(ctx, `INSERT INTO mail_kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v`, kvConfigKey, enc); err != nil {
		return ConfigStatus{}, err
	}
	return s.ConfigStatus(ctx), nil
}

// ---------------------------------------------------------------------------------------------------------------- OAuth 2.0 + PKCE

func randToken(n int) (string, error) {
	b := make([]byte, n)
	if _, err := rand.Read(b); err != nil {
		return "", err
	}
	return base64.RawURLEncoding.EncodeToString(b), nil
}

// StartOAuth begins a Microsoft OAuth 2.0 Authorization Code + PKCE flow and returns the authorize URL.
func (s *Service) StartOAuth(ctx context.Context, hint string) (string, error) {
	cfg, _, err := s.activeConfig(ctx)
	if err != nil || cfg == nil || cfg.ClientID == "" {
		return "", ErrUnconfigured
	}
	state, err := randToken(32)
	if err != nil {
		return "", err
	}
	verifier, err := randToken(32)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256([]byte(verifier))
	challenge := base64.RawURLEncoding.EncodeToString(sum[:])

	now := s.clock()
	s.mu.Lock()
	for k, v := range s.pending {
		if now.After(v.expires) {
			delete(s.pending, k)
		}
	}
	if len(s.pending) >= maxPendingAuth {
		s.mu.Unlock()
		return "", ErrRateLimited
	}
	s.pending[state] = pendingAuth{verifier: verifier, tenant: cfg.Tenant, expires: now.Add(pendingTTL)}
	s.mu.Unlock()

	q := url.Values{
		"client_id":             {cfg.ClientID},
		"response_type":         {"code"},
		"redirect_uri":          {s.RedirectURL},
		"response_mode":         {"query"},
		"scope":                 {strings.Join(Scopes, " ")},
		"state":                 {state},
		"code_challenge":        {challenge},
		"code_challenge_method": {"S256"},
		"prompt":                {"select_account"},
	}
	if h := strings.TrimSpace(hint); h != "" {
		q.Set("login_hint", h)
	}
	return fmt.Sprintf("%s/%s/oauth2/v2.0/authorize?%s", s.authBase(), url.PathEscape(cfg.Tenant), q.Encode()), nil
}

type tokenResponse struct {
	AccessToken  string `json:"access_token"`
	RefreshToken string `json:"refresh_token"`
	ExpiresIn    int    `json:"expires_in"`
	Scope        string `json:"scope"`
	Error        string `json:"error"`
	ErrorDesc    string `json:"error_description"`
}

// CompleteResult is returned when an Outlook OAuth callback succeeds.
type CompleteResult struct {
	AccountID string
	Email     string
	Scopes    []string
}

// CompleteOAuth finishes the OAuth callback, exchanges the code with PKCE, reads the account profile, and persists the integration.
func (s *Service) CompleteOAuth(ctx context.Context, code, state string) (*CompleteResult, error) {
	if code == "" || state == "" {
		return nil, ErrState
	}
	s.mu.Lock()
	pend, ok := s.pending[state]
	delete(s.pending, state)
	s.mu.Unlock()
	if !ok || s.clock().After(pend.expires) {
		return nil, ErrState
	}

	cfg, _, err := s.activeConfig(ctx)
	if err != nil || cfg == nil || cfg.ClientID == "" {
		return nil, ErrUnconfigured
	}
	tenant := pend.tenant
	if tenant == "" {
		tenant = cfg.Tenant
	}
	form := url.Values{
		"client_id":     {cfg.ClientID},
		"grant_type":    {"authorization_code"},
		"code":          {code},
		"redirect_uri":  {s.RedirectURL},
		"code_verifier": {pend.verifier},
		"scope":         {strings.Join(Scopes, " ")},
	}
	if cfg.ClientSecret != "" {
		form.Set("client_secret", cfg.ClientSecret)
	}
	tok, err := s.postToken(ctx, tenant, form)
	if err != nil {
		return nil, err
	}
	if tok.RefreshToken == "" {
		return nil, ErrNoRefresh
	}
	email, err := s.fetchProfileEmail(ctx, tok.AccessToken)
	if err != nil || email == "" {
		return nil, ErrExchange
	}
	granted := strings.Fields(tok.Scope)
	if len(granted) == 0 {
		granted = Scopes
	}
	secBytes, _ := json.Marshal(accountSecret{RefreshToken: tok.RefreshToken, Tenant: tenant}) // #nosec G117 -- Upsert seals the token before storage.
	acctID, err := s.Ints.Upsert(ctx, integrations.ProviderOutlook, email, email, granted, secBytes)
	if err != nil {
		return nil, err
	}
	exp := s.clock().Add(time.Duration(max(tok.ExpiresIn, 60)) * time.Second)
	s.mu.Lock()
	s.tokens[acctID] = cachedToken{access: tok.AccessToken, expiry: exp}
	s.mu.Unlock()
	return &CompleteResult{AccountID: acctID, Email: email, Scopes: granted}, nil
}

func (s *Service) postToken(ctx context.Context, tenant string, form url.Values) (*tokenResponse, error) {
	endpoint := fmt.Sprintf("%s/%s/oauth2/v2.0/token", s.authBase(), url.PathEscape(tenant))
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, strings.NewReader(form.Encode()))
	if err != nil {
		return nil, ErrExchange
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	req.Header.Set("Accept", "application/json")
	resp, err := s.HTTP.Do(req)
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrExchange, err)
	}
	defer func() { _ = resp.Body.Close() }()
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 256<<10))
	var tok tokenResponse
	_ = json.Unmarshal(body, &tok)
	if resp.StatusCode != http.StatusOK || tok.AccessToken == "" {
		if tok.Error == "invalid_grant" || tok.Error == "interaction_required" || tok.Error == "consent_required" {
			return nil, ErrReconnect
		}
		return nil, fmt.Errorf("%w: status %d (%s)", ErrExchange, resp.StatusCode, tok.Error)
	}
	return &tok, nil
}

func (s *Service) fetchProfileEmail(ctx context.Context, access string) (string, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, s.graphBase()+"/me?$select=mail,userPrincipalName,displayName", nil)
	if err != nil {
		return "", err
	}
	req.Header.Set("Authorization", "Bearer "+access)
	req.Header.Set("Accept", "application/json")
	resp, err := s.HTTP.Do(req)
	if err != nil {
		return "", err
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("%w: profile %d", ErrUpstream, resp.StatusCode)
	}
	var me struct {
		Mail              string `json:"mail"`
		UserPrincipalName string `json:"userPrincipalName"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 64<<10)).Decode(&me); err != nil {
		return "", err
	}
	email := strings.TrimSpace(me.Mail)
	if email == "" {
		email = strings.TrimSpace(me.UserPrincipalName)
	}
	return strings.ToLower(email), nil
}

func (s *Service) accessToken(ctx context.Context, acctID string, forceRefresh bool) (string, error) {
	now := s.clock()
	if !forceRefresh {
		s.mu.Lock()
		c, ok := s.tokens[acctID]
		s.mu.Unlock()
		if ok && now.Before(c.expiry.Add(-2*time.Minute)) {
			return c.access, nil
		}
	}
	rec, err := s.Ints.Get(ctx, acctID)
	if err != nil {
		if errors.Is(err, integrations.ErrNotFound) {
			return "", ErrNotFound
		}
		return "", err
	}
	if rec.Provider != integrations.ProviderOutlook {
		return "", ErrNotFound
	}
	if rec.Status == integrations.StatusRevoked {
		return "", ErrReconnect
	}
	rawSec, err := s.Ints.Secret(ctx, acctID)
	if err != nil {
		return "", err
	}
	var sec accountSecret
	if err := json.Unmarshal(rawSec, &sec); err != nil || sec.RefreshToken == "" {
		return "", ErrReconnect
	}
	cfg, _, err := s.activeConfig(ctx)
	if err != nil || cfg == nil || cfg.ClientID == "" {
		return "", ErrUnconfigured
	}
	tenant := sec.Tenant
	if tenant == "" {
		tenant = cfg.Tenant
	}
	form := url.Values{
		"client_id":     {cfg.ClientID},
		"grant_type":    {"refresh_token"},
		"refresh_token": {sec.RefreshToken},
		"scope":         {strings.Join(Scopes, " ")},
	}
	if cfg.ClientSecret != "" {
		form.Set("client_secret", cfg.ClientSecret)
	}
	tok, err := s.postToken(ctx, tenant, form)
	if err != nil {
		if errors.Is(err, ErrReconnect) {
			_ = s.Ints.SetStatus(ctx, acctID, integrations.StatusRevoked)
			s.mu.Lock()
			delete(s.tokens, acctID)
			s.mu.Unlock()
		}
		return "", err
	}
	// Persist rotated refresh token when Microsoft issues a new one.
	if tok.RefreshToken != "" && tok.RefreshToken != sec.RefreshToken {
		newSec, _ := json.Marshal(accountSecret{RefreshToken: tok.RefreshToken, Tenant: tenant}) // #nosec G117 -- Upsert seals the token before storage.
		_, _ = s.Ints.Upsert(ctx, integrations.ProviderOutlook, rec.Label, rec.Account, rec.Scopes, newSec)
	}
	exp := s.clock().Add(time.Duration(max(tok.ExpiresIn, 60)) * time.Second)
	s.mu.Lock()
	s.tokens[acctID] = cachedToken{access: tok.AccessToken, expiry: exp}
	s.mu.Unlock()
	return tok.AccessToken, nil
}

func (s *Service) graphDo(ctx context.Context, acctID, method, path string, body []byte, contentType string, extraHeaders map[string]string) (int, []byte, error) {
	run := func(force bool) (int, []byte, error) {
		tok, err := s.accessToken(ctx, acctID, force)
		if err != nil {
			return 0, nil, err
		}
		var rdr io.Reader
		if body != nil {
			rdr = bytes.NewReader(body)
		}
		req, err := http.NewRequestWithContext(ctx, method, s.graphBase()+path, rdr)
		if err != nil {
			return 0, nil, err
		}
		req.Header.Set("Authorization", "Bearer "+tok)
		req.Header.Set("Accept", "application/json")
		if contentType != "" {
			req.Header.Set("Content-Type", contentType)
		}
		for k, v := range extraHeaders {
			req.Header.Set(k, v)
		}
		resp, err := s.HTTP.Do(req)
		if err != nil {
			return 0, nil, fmt.Errorf("%w: %v", ErrUpstream, err)
		}
		defer func() { _ = resp.Body.Close() }()
		b, err := io.ReadAll(io.LimitReader(resp.Body, maxGraphResp))
		if err != nil {
			return resp.StatusCode, nil, err
		}
		return resp.StatusCode, b, nil
	}
	code, b, err := run(false)
	if err == nil && code == http.StatusUnauthorized {
		code, b, err = run(true)
		if err == nil && code == http.StatusUnauthorized {
			_ = s.Ints.SetStatus(ctx, acctID, integrations.StatusRevoked)
			return code, b, ErrReconnect
		}
	}
	return code, b, err
}

// ---------------------------------------------------------------------------------------------------------------- Graph Mail models (Nyxholm-compatible)

// Label matches apps/web/src/lib/mail/gmail.ts GLabel.
type Label struct {
	ID             string `json:"id"`
	Name           string `json:"name"`
	Type           string `json:"type,omitempty"`
	MessagesUnread int    `json:"messagesUnread,omitempty"`
	ThreadsUnread  int    `json:"threadsUnread,omitempty"`
}

// Address matches apps/web/src/lib/mail/gmail.ts Address.
type Address struct {
	Name  string `json:"name"`
	Email string `json:"email"`
}

// Attachment matches apps/web/src/lib/mail/gmail.ts Attachment.
type Attachment struct {
	ID        string `json:"id"`
	MessageID string `json:"messageId"`
	Filename  string `json:"filename"`
	MimeType  string `json:"mimeType"`
	Size      int    `json:"size"`
	InlineCid string `json:"inlineCid,omitempty"`
}

// MailMessage matches apps/web/src/lib/mail/gmail.ts MailMessage.
type MailMessage struct {
	ID              string       `json:"id"`
	ThreadID        string       `json:"threadId"`
	Labels          []string     `json:"labels"`
	Date            int64        `json:"date"`
	From            Address      `json:"from"`
	To              []Address    `json:"to"`
	Cc              []Address    `json:"cc"`
	ReplyTo         *Address     `json:"replyTo,omitempty"`
	Subject         string       `json:"subject"`
	MessageID       string       `json:"messageId"`
	References      string       `json:"references"`
	InReplyTo       string       `json:"inReplyTo"`
	ListUnsubscribe string       `json:"listUnsubscribe,omitempty"`
	Text            string       `json:"text"`
	HTML            string       `json:"html"`
	Attachments     []Attachment `json:"attachments"`
	Snippet         string       `json:"snippet"`
	Unread          bool         `json:"unread"`
	Starred         bool         `json:"starred"`
}

// ThreadView matches apps/web/src/lib/mail/gmail.ts ThreadView.
type ThreadView struct {
	ID            string        `json:"id"`
	Messages      []MailMessage `json:"messages"`
	Subject       string        `json:"subject"`
	Unread        bool          `json:"unread"`
	Starred       bool          `json:"starred"`
	Labels        []string      `json:"labels"`
	Last          int64         `json:"last"`
	From          Address       `json:"from"`
	Snippet       string        `json:"snippet"`
	HasAttachment bool          `json:"hasAttachment"`
	Participants  []string      `json:"participants"`
}

// ThreadList matches Gmail listThreadIds response.
type ThreadList struct {
	Threads       []ThreadRef `json:"threads"`
	NextPageToken string      `json:"nextPageToken,omitempty"`
}

// ThreadRef is one conversation id.
type ThreadRef struct {
	ID string `json:"id"`
}

// ProfileInfo returns mailbox identity & unread count.
type ProfileInfo struct {
	EmailAddress  string `json:"emailAddress"`
	DisplayName   string `json:"displayName,omitempty"`
	ThreadsUnread int    `json:"threadsUnread"`
}

type graphFolder struct {
	ID              string `json:"id"`
	DisplayName     string `json:"displayName"`
	UnreadItemCount int    `json:"unreadItemCount"`
	TotalItemCount  int    `json:"totalItemCount"`
	WellKnownName   string `json:"wellKnownName"`
}

type wellKnownSpec struct {
	graphName string
	sysLabel  string
}

var wellKnownFolders = []wellKnownSpec{
	{"inbox", "INBOX"},
	{"sentitems", "SENT"},
	{"drafts", "DRAFT"},
	{"deleteditems", "TRASH"},
	{"junkemail", "SPAM"},
	{"archive", "ARCHIVE"},
}

var sysToGraphFolder = map[string]string{
	"INBOX":   "inbox",
	"SENT":    "sentitems",
	"DRAFT":   "drafts",
	"TRASH":   "deleteditems",
	"SPAM":    "junkemail",
	"ARCHIVE": "archive",
}

// ---------------------------------------------------------------------------------------------------------------- Graph Mail operations

// Profile checks the mailbox health and returns email address + inbox unread count.
func (s *Service) Profile(ctx context.Context, acctID string) (*ProfileInfo, error) {
	code, b, err := s.graphDo(ctx, acctID, http.MethodGet, "/me?$select=mail,userPrincipalName,displayName", nil, "", nil)
	if err != nil {
		return nil, err
	}
	if code/100 != 2 {
		return nil, fmt.Errorf("%w: profile %d", ErrUpstream, code)
	}
	var me struct {
		Mail              string `json:"mail"`
		UserPrincipalName string `json:"userPrincipalName"`
		DisplayName       string `json:"displayName"`
	}
	if err := json.Unmarshal(b, &me); err != nil {
		return nil, err
	}
	email := strings.TrimSpace(me.Mail)
	if email == "" {
		email = strings.TrimSpace(me.UserPrincipalName)
	}
	unread := 0
	if ic, ib, ierr := s.graphDo(ctx, acctID, http.MethodGet, "/me/mailFolders/inbox?$select=id,unreadItemCount", nil, "", nil); ierr == nil && ic/100 == 2 {
		var f graphFolder
		if json.Unmarshal(ib, &f) == nil {
			unread = f.UnreadItemCount
		}
	}
	return &ProfileInfo{
		EmailAddress:  strings.ToLower(email),
		DisplayName:   me.DisplayName,
		ThreadsUnread: unread,
	}, nil
}

func (s *Service) resolveWellKnown(ctx context.Context, acctID string) (map[string]string, map[string]string) {
	now := s.clock()
	s.mu.Lock()
	if c, ok := s.folders[acctID]; ok && now.Before(c.expiry) {
		s.mu.Unlock()
		return c.idToSys, c.sysToID
	}
	s.mu.Unlock()

	idToSys := map[string]string{}
	sysToID := map[string]string{}
	var wg sync.WaitGroup
	var mu sync.Mutex
	for _, wk := range wellKnownFolders {
		wg.Add(1)
		go func(w wellKnownSpec) {
			defer wg.Done()
			code, b, err := s.graphDo(ctx, acctID, http.MethodGet, "/me/mailFolders/"+w.graphName+"?$select=id", nil, "", nil)
			if err != nil || code/100 != 2 {
				return
			}
			var f graphFolder
			if json.Unmarshal(b, &f) == nil && f.ID != "" {
				mu.Lock()
				idToSys[f.ID] = w.sysLabel
				sysToID[w.sysLabel] = f.ID
				mu.Unlock()
			}
		}(wk)
	}
	wg.Wait()

	s.mu.Lock()
	s.folders[acctID] = folderCacheEntry{idToSys: idToSys, sysToID: sysToID, expiry: now.Add(folderCacheTTL)}
	s.mu.Unlock()
	return idToSys, sysToID
}

// ListFolders lists system and custom Outlook mail folders mapped to Nyxholm GLabel format.
func (s *Service) ListFolders(ctx context.Context, acctID string) ([]Label, error) {
	code, b, err := s.graphDo(ctx, acctID, http.MethodGet, "/me/mailFolders?$top=100&$select=id,displayName,unreadItemCount,totalItemCount", nil, "", nil)
	if err != nil {
		return nil, err
	}
	if code/100 != 2 {
		return nil, fmt.Errorf("%w: folders %d", ErrUpstream, code)
	}
	var res struct {
		Value []graphFolder `json:"value"`
	}
	if err := json.Unmarshal(b, &res); err != nil {
		return nil, err
	}
	idToSys, _ := s.resolveWellKnown(ctx, acctID)

	labels := make([]Label, 0, len(res.Value))
	for _, f := range res.Value {
		sys := idToSys[f.ID]
		if sys == "" && f.WellKnownName != "" {
			for _, wk := range wellKnownFolders {
				if strings.EqualFold(wk.graphName, f.WellKnownName) {
					sys = wk.sysLabel
					break
				}
			}
		}
		if sys != "" {
			labels = append(labels, Label{
				ID:             sys,
				Name:           f.DisplayName,
				Type:           "system",
				MessagesUnread: f.UnreadItemCount,
				ThreadsUnread:  f.UnreadItemCount,
			})
			continue
		}
		// Hide Outlook internal system folders that aren't user mail folders.
		lower := strings.ToLower(strings.TrimSpace(f.DisplayName))
		if lower == "outbox" || lower == "conversation history" || lower == "sync issues" || lower == "rss feeds" || lower == "scheduled" {
			continue
		}
		labels = append(labels, Label{
			ID:             f.ID,
			Name:           f.DisplayName,
			Type:           "user",
			MessagesUnread: f.UnreadItemCount,
			ThreadsUnread:  f.UnreadItemCount,
		})
	}
	return labels, nil
}

// CreateFolder creates a custom mail folder in Outlook (maps to Nyxholm "Create Label").
func (s *Service) CreateFolder(ctx context.Context, acctID, name string) (*Label, error) {
	name = strings.TrimSpace(name)
	if name == "" || len(name) > 120 {
		return nil, ErrInvalid
	}
	payload, _ := json.Marshal(map[string]string{"displayName": name})
	code, b, err := s.graphDo(ctx, acctID, http.MethodPost, "/me/mailFolders", payload, "application/json", nil)
	if err != nil {
		return nil, err
	}
	if code/100 != 2 {
		return nil, fmt.Errorf("%w: create folder %d", ErrUpstream, code)
	}
	var f graphFolder
	if err := json.Unmarshal(b, &f); err != nil {
		return nil, err
	}
	return &Label{ID: f.ID, Name: f.DisplayName, Type: "user"}, nil
}

func extractNextToken(nextLink string) string {
	if nextLink == "" {
		return ""
	}
	u, err := url.Parse(nextLink)
	if err != nil {
		return ""
	}
	q := u.Query()
	if st := q.Get("$skiptoken"); st != "" {
		return "st:" + st
	}
	if sk := q.Get("$skip"); sk != "" {
		if _, err := strconv.Atoi(sk); err == nil {
			return "sk:" + sk
		}
	}
	return ""
}

// ListThreads lists deduplicated conversation IDs matching folder/label and optional search query.
func (s *Service) ListThreads(ctx context.Context, acctID, label, q, pageToken string, maxItems int) (*ThreadList, error) {
	if maxItems <= 0 || maxItems > 50 {
		maxItems = 25
	}
	// Request extra messages so deduplicating into conversations yields up to maxItems.
	top := min(maxItems*2, 100)
	params := url.Values{
		"$select": {"id,conversationId,receivedDateTime"},
		"$top":    {strconv.Itoa(top)},
	}
	var path string
	var headers map[string]string
	trimmedQ := strings.TrimSpace(q)

	switch {
	case trimmedQ != "":
		path = "/me/messages"
		escaped := strings.ReplaceAll(trimmedQ, `"`, `\"`)
		params.Set("$search", `"`+escaped+`"`)
		headers = map[string]string{"ConsistencyLevel": "eventual"}
	case label == "STARRED":
		path = "/me/messages"
		params.Set("$filter", "flag/flagStatus eq 'flagged'")
		params.Set("$orderby", "receivedDateTime desc")
	case label == "" || label == "ALL":
		path = "/me/messages"
		params.Set("$orderby", "receivedDateTime desc")
	default:
		if wk, ok := sysToGraphFolder[label]; ok {
			path = "/me/mailFolders/" + wk + "/messages"
		} else {
			path = "/me/mailFolders/" + url.PathEscape(label) + "/messages"
		}
		params.Set("$orderby", "receivedDateTime desc")
	}

	if strings.HasPrefix(pageToken, "st:") {
		params.Set("$skiptoken", strings.TrimPrefix(pageToken, "st:"))
	} else if strings.HasPrefix(pageToken, "sk:") {
		if n, err := strconv.Atoi(strings.TrimPrefix(pageToken, "sk:")); err == nil && n > 0 {
			params.Set("$skip", strconv.Itoa(n))
		}
	}

	code, b, err := s.graphDo(ctx, acctID, http.MethodGet, path+"?"+params.Encode(), nil, "", headers)
	if err != nil {
		return nil, err
	}
	if code/100 != 2 {
		return nil, fmt.Errorf("%w: list threads %d", ErrUpstream, code)
	}
	var res struct {
		Value    []struct{ ID, ConversationID string } `json:"value"`
		NextLink string                                `json:"@odata.nextLink"`
	}
	if err := json.Unmarshal(b, &res); err != nil {
		return nil, err
	}
	seen := map[string]bool{}
	threads := make([]ThreadRef, 0, min(len(res.Value), maxItems))
	for _, m := range res.Value {
		cid := m.ConversationID
		if cid == "" {
			cid = m.ID
		}
		if seen[cid] {
			continue
		}
		seen[cid] = true
		threads = append(threads, ThreadRef{ID: cid})
		if len(threads) >= maxItems {
			break
		}
	}
	return &ThreadList{
		Threads:       threads,
		NextPageToken: extractNextToken(res.NextLink),
	}, nil
}

type graphEmailAddr struct {
	Name    string `json:"name"`
	Address string `json:"address"`
}

type graphRecipient struct {
	EmailAddress graphEmailAddr `json:"emailAddress"`
}

type graphMessage struct {
	ID                string           `json:"id"`
	ConversationID    string           `json:"conversationId"`
	Subject           string           `json:"subject"`
	BodyPreview       string           `json:"bodyPreview"`
	ReceivedDateTime  string           `json:"receivedDateTime"`
	SentDateTime      string           `json:"sentDateTime"`
	IsRead            bool             `json:"isRead"`
	IsDraft           bool             `json:"isDraft"`
	HasAttachments    bool             `json:"hasAttachments"`
	ParentFolderID    string           `json:"parentFolderId"`
	InternetMessageID string           `json:"internetMessageId"`
	From              *graphRecipient  `json:"from"`
	ToRecipients      []graphRecipient `json:"toRecipients"`
	CcRecipients      []graphRecipient `json:"ccRecipients"`
	ReplyTo           []graphRecipient `json:"replyTo"`
	Flag              struct {
		FlagStatus string `json:"flagStatus"`
	} `json:"flag"`
	Body struct {
		ContentType string `json:"contentType"`
		Content     string `json:"content"`
	} `json:"body"`
	InternetMessageHeaders []struct {
		Name  string `json:"name"`
		Value string `json:"value"`
	} `json:"internetMessageHeaders"`
}

func odataEscape(s string) string {
	return strings.ReplaceAll(s, "'", "''")
}

func toAddr(r *graphRecipient) Address {
	if r == nil {
		return Address{}
	}
	return Address{Name: r.EmailAddress.Name, Email: strings.ToLower(strings.TrimSpace(r.EmailAddress.Address))}
}

func toAddrs(rs []graphRecipient) []Address {
	out := make([]Address, 0, len(rs))
	for _, r := range rs {
		if r.EmailAddress.Address != "" {
			out = append(out, Address{Name: r.EmailAddress.Name, Email: strings.ToLower(strings.TrimSpace(r.EmailAddress.Address))})
		}
	}
	return out
}

func addrDisplay(a Address) string {
	if a.Name != "" {
		return a.Name
	}
	return a.Email
}

func (s *Service) listConversationMessages(ctx context.Context, acctID, conversationID string, full bool) ([]graphMessage, error) {
	if strings.TrimSpace(conversationID) == "" {
		return nil, ErrInvalid
	}
	sel := "id,conversationId,subject,bodyPreview,receivedDateTime,sentDateTime,isRead,isDraft,hasAttachments,parentFolderId,internetMessageId,from,toRecipients,ccRecipients,replyTo,flag"
	if full {
		sel += ",body,internetMessageHeaders"
	}
	params := url.Values{
		"$filter": {fmt.Sprintf("conversationId eq '%s'", odataEscape(conversationID))},
		"$select": {sel},
		"$top":    {"50"},
	}
	code, b, err := s.graphDo(ctx, acctID, http.MethodGet, "/me/messages?"+params.Encode(), nil, "", nil)
	if err != nil {
		return nil, err
	}
	if code/100 != 2 {
		return nil, fmt.Errorf("%w: get thread %d", ErrUpstream, code)
	}
	var res struct {
		Value []graphMessage `json:"value"`
	}
	if err := json.Unmarshal(b, &res); err != nil {
		return nil, err
	}
	if len(res.Value) == 0 {
		// Fallback: caller may have passed a single message id directly.
		mcode, mb, merr := s.graphDo(ctx, acctID, http.MethodGet, "/me/messages/"+url.PathEscape(conversationID)+"?$select="+url.QueryEscape(sel), nil, "", nil)
		if merr == nil && mcode/100 == 2 {
			var single graphMessage
			if json.Unmarshal(mb, &single) == nil && single.ID != "" {
				return []graphMessage{single}, nil
			}
		}
		return nil, ErrNotFound
	}
	return res.Value, nil
}

func (s *Service) listMessageAttachments(ctx context.Context, acctID, msgID string) []Attachment {
	code, b, err := s.graphDo(ctx, acctID, http.MethodGet, "/me/messages/"+url.PathEscape(msgID)+"/attachments?$select=id,name,contentType,size,isInline,contentId", nil, "", nil)
	if err != nil || code/100 != 2 {
		return nil
	}
	var res struct {
		Value []struct {
			ODataType   string `json:"@odata.type"`
			ID          string `json:"id"`
			Name        string `json:"name"`
			ContentType string `json:"contentType"`
			Size        int    `json:"size"`
			IsInline    bool   `json:"isInline"`
			ContentID   string `json:"contentId"`
		} `json:"value"`
	}
	if json.Unmarshal(b, &res) != nil {
		return nil
	}
	out := make([]Attachment, 0, len(res.Value))
	for _, a := range res.Value {
		if a.ODataType != "" && !strings.Contains(strings.ToLower(a.ODataType), "fileattachment") {
			continue
		}
		mt := a.ContentType
		if mt == "" {
			mt = "application/octet-stream"
		}
		cid := strings.Trim(a.ContentID, "<>")
		if !a.IsInline {
			cid = ""
		}
		out = append(out, Attachment{
			ID:        a.ID,
			MessageID: msgID,
			Filename:  a.Name,
			MimeType:  mt,
			Size:      a.Size,
			InlineCid: cid,
		})
	}
	return out
}

// GetThread returns one Outlook conversation in Nyxholm's exact ThreadView format.
func (s *Service) GetThread(ctx context.Context, acctID, conversationID string, full bool) (*ThreadView, error) {
	msgs, err := s.listConversationMessages(ctx, acctID, conversationID, full)
	if err != nil {
		return nil, err
	}
	idToSys, _ := s.resolveWellKnown(ctx, acctID)

	outMsgs := make([]MailMessage, 0, len(msgs))
	for _, m := range msgs {
		ts := m.ReceivedDateTime
		if ts == "" {
			ts = m.SentDateTime
		}
		var dateMs int64
		if t, err := time.Parse(time.RFC3339, ts); err == nil {
			dateMs = t.UnixMilli()
		}
		labels := []string{}
		if sys, ok := idToSys[m.ParentFolderID]; ok {
			labels = append(labels, sys)
		} else if m.ParentFolderID != "" {
			labels = append(labels, m.ParentFolderID)
		}
		if m.IsDraft {
			labels = appendUnique(labels, "DRAFT")
		}
		unread := !m.IsRead
		if unread {
			labels = appendUnique(labels, "UNREAD")
		}
		starred := strings.EqualFold(m.Flag.FlagStatus, "flagged")
		if starred {
			labels = appendUnique(labels, "STARRED")
		}

		var replyTo *Address
		if len(m.ReplyTo) > 0 && m.ReplyTo[0].EmailAddress.Address != "" {
			a := toAddr(&m.ReplyTo[0])
			replyTo = &a
		}
		var refs, inReplyTo, unsub string
		for _, h := range m.InternetMessageHeaders {
			switch strings.ToLower(h.Name) {
			case "references":
				refs = h.Value
			case "in-reply-to":
				inReplyTo = h.Value
			case "list-unsubscribe":
				unsub = h.Value
			}
		}

		var text, html string
		if full {
			if strings.EqualFold(m.Body.ContentType, "html") {
				html = m.Body.Content
				text = m.BodyPreview
			} else {
				text = m.Body.Content
			}
		} else {
			text = m.BodyPreview
		}

		var atts []Attachment
		if full && m.HasAttachments {
			atts = s.listMessageAttachments(ctx, acctID, m.ID)
		} else {
			atts = []Attachment{}
		}

		tid := m.ConversationID
		if tid == "" {
			tid = conversationID
		}
		outMsgs = append(outMsgs, MailMessage{
			ID:              m.ID,
			ThreadID:        tid,
			Labels:          labels,
			Date:            dateMs,
			From:            toAddr(m.From),
			To:              toAddrs(m.ToRecipients),
			Cc:              toAddrs(m.CcRecipients),
			ReplyTo:         replyTo,
			Subject:         m.Subject,
			MessageID:       m.InternetMessageID,
			References:      refs,
			InReplyTo:       inReplyTo,
			ListUnsubscribe: unsub,
			Text:            text,
			HTML:            html,
			Attachments:     atts,
			Snippet:         m.BodyPreview,
			Unread:          unread,
			Starred:         starred,
		})
	}

	sort.Slice(outMsgs, func(i, j int) bool { return outMsgs[i].Date < outMsgs[j].Date })

	labelSet := []string{}
	participants := []string{}
	unreadAny := false
	starredAny := false
	hasAtt := false
	for i, m := range outMsgs {
		if m.Unread {
			unreadAny = true
		}
		if m.Starred {
			starredAny = true
		}
		for _, l := range m.Labels {
			labelSet = appendUnique(labelSet, l)
		}
		if p := addrDisplay(m.From); p != "" {
			participants = appendUnique(participants, p)
		}
		if len(m.Attachments) > 0 {
			for _, a := range m.Attachments {
				if a.InlineCid == "" {
					hasAtt = true
					break
				}
			}
		} else if !full && msgs[i].HasAttachments {
			// Metadata view: still surface the paperclip indicator from Graph's hasAttachments flag.
			hasAtt = true
		}
	}
	// Preserve hasAttachments across sorting when metadata-only.
	if !full {
		for _, gm := range msgs {
			if gm.HasAttachments {
				hasAtt = true
				break
			}
		}
	}

	last := outMsgs[len(outMsgs)-1]
	subj := outMsgs[0].Subject
	if subj == "" {
		subj = "(no subject)"
	}
	return &ThreadView{
		ID:            conversationID,
		Messages:      outMsgs,
		Subject:       subj,
		Unread:        unreadAny,
		Starred:       starredAny,
		Labels:        labelSet,
		Last:          last.Date,
		From:          last.From,
		Snippet:       last.Snippet,
		HasAttachment: hasAtt,
		Participants:  participants,
	}, nil
}

func appendUnique(xs []string, x string) []string {
	for _, cur := range xs {
		if cur == x {
			return xs
		}
	}
	return append(xs, x)
}

func containsStr(xs []string, target string) bool {
	for _, x := range xs {
		if x == target {
			return true
		}
	}
	return false
}

// ModifyThread applies Nyxholm label mutations (UNREAD, STARRED, INBOX, SPAM, or custom folder IDs) to every message in a conversation.
func (s *Service) ModifyThread(ctx context.Context, acctID, conversationID string, addLabels, removeLabels []string) error {
	msgs, err := s.listConversationMessages(ctx, acctID, conversationID, false)
	if err != nil {
		return err
	}
	patch := map[string]any{}
	if containsStr(removeLabels, "UNREAD") {
		patch["isRead"] = true
	} else if containsStr(addLabels, "UNREAD") {
		patch["isRead"] = false
	}
	if containsStr(addLabels, "STARRED") {
		patch["flag"] = map[string]string{"flagStatus": "flagged"}
	} else if containsStr(removeLabels, "STARRED") {
		patch["flag"] = map[string]string{"flagStatus": "notFlagged"}
	}

	destFolder := ""
	switch {
	case containsStr(addLabels, "SPAM"):
		destFolder = "junkemail"
	case containsStr(addLabels, "INBOX"):
		destFolder = "inbox"
	default:
		for _, l := range addLabels {
			if l != "UNREAD" && l != "STARRED" && l != "SENT" && l != "DRAFT" && l != "TRASH" && l != "ARCHIVE" {
				destFolder = l
				break
			}
		}
		if destFolder == "" && containsStr(removeLabels, "INBOX") {
			destFolder = "archive"
		} else if destFolder == "" && containsStr(removeLabels, "SPAM") {
			destFolder = "inbox"
		}
	}

	var patchBody, moveBody []byte
	if len(patch) > 0 {
		patchBody, _ = json.Marshal(patch)
	}
	if destFolder != "" {
		moveBody, _ = json.Marshal(map[string]string{"destinationId": destFolder})
	}

	for _, m := range msgs {
		if len(patchBody) > 0 {
			code, _, err := s.graphDo(ctx, acctID, http.MethodPatch, "/me/messages/"+url.PathEscape(m.ID), patchBody, "application/json", nil)
			if err != nil {
				return err
			}
			if code/100 != 2 {
				return fmt.Errorf("%w: patch message %d", ErrUpstream, code)
			}
		}
		if len(moveBody) > 0 {
			code, _, err := s.graphDo(ctx, acctID, http.MethodPost, "/me/messages/"+url.PathEscape(m.ID)+"/move", moveBody, "application/json", nil)
			if err != nil {
				return err
			}
			if code/100 != 2 && code != http.StatusNotFound {
				return fmt.Errorf("%w: move message %d", ErrUpstream, code)
			}
		}
	}
	return nil
}

// TrashThread moves all messages in the conversation to Deleted Items.
func (s *Service) TrashThread(ctx context.Context, acctID, conversationID string) error {
	return s.moveConversation(ctx, acctID, conversationID, "deleteditems")
}

// UntrashThread moves all messages in the conversation back to Inbox.
func (s *Service) UntrashThread(ctx context.Context, acctID, conversationID string) error {
	return s.moveConversation(ctx, acctID, conversationID, "inbox")
}

func (s *Service) moveConversation(ctx context.Context, acctID, conversationID, destinationID string) error {
	msgs, err := s.listConversationMessages(ctx, acctID, conversationID, false)
	if err != nil {
		return err
	}
	moveBody, _ := json.Marshal(map[string]string{"destinationId": destinationID})
	for _, m := range msgs {
		code, _, err := s.graphDo(ctx, acctID, http.MethodPost, "/me/messages/"+url.PathEscape(m.ID)+"/move", moveBody, "application/json", nil)
		if err != nil {
			return err
		}
		if code/100 != 2 && code != http.StatusNotFound {
			return fmt.Errorf("%w: move %d", ErrUpstream, code)
		}
	}
	return nil
}

// DeleteThreadForever permanently deletes all messages in the conversation.
func (s *Service) DeleteThreadForever(ctx context.Context, acctID, conversationID string) error {
	msgs, err := s.listConversationMessages(ctx, acctID, conversationID, false)
	if err != nil {
		return err
	}
	for _, m := range msgs {
		code, _, err := s.graphDo(ctx, acctID, http.MethodDelete, "/me/messages/"+url.PathEscape(m.ID), nil, "", nil)
		if err != nil {
			return err
		}
		if code/100 != 2 && code != http.StatusNotFound {
			return fmt.Errorf("%w: delete %d", ErrUpstream, code)
		}
	}
	return nil
}

// EmptyFolder permanently deletes messages inside TRASH (deleteditems) or SPAM (junkemail).
func (s *Service) EmptyFolder(ctx context.Context, acctID, folder string) (int, error) {
	wk := ""
	switch folder {
	case "TRASH":
		wk = "deleteditems"
	case "SPAM":
		wk = "junkemail"
	default:
		return 0, ErrInvalid
	}
	deleted := 0
	for range 10 {
		code, b, err := s.graphDo(ctx, acctID, http.MethodGet, "/me/mailFolders/"+wk+"/messages?$select=id&$top=50", nil, "", nil)
		if err != nil {
			return deleted, err
		}
		if code/100 != 2 {
			return deleted, fmt.Errorf("%w: list folder %d", ErrUpstream, code)
		}
		var res struct {
			Value []struct{ ID string } `json:"value"`
		}
		if err := json.Unmarshal(b, &res); err != nil {
			return deleted, err
		}
		if len(res.Value) == 0 {
			break
		}
		for _, m := range res.Value {
			dc, _, derr := s.graphDo(ctx, acctID, http.MethodDelete, "/me/messages/"+url.PathEscape(m.ID), nil, "", nil)
			if derr != nil {
				return deleted, derr
			}
			if dc/100 == 2 {
				deleted++
			}
		}
		if len(res.Value) < 50 {
			break
		}
	}
	return deleted, nil
}

// AttachmentBytes downloads one file attachment and returns its decoded bytes and MIME content type.
func (s *Service) AttachmentBytes(ctx context.Context, acctID, msgID, attID string) ([]byte, string, error) {
	if msgID == "" || attID == "" {
		return nil, "", ErrInvalid
	}
	code, b, err := s.graphDo(ctx, acctID, http.MethodGet, "/me/messages/"+url.PathEscape(msgID)+"/attachments/"+url.PathEscape(attID), nil, "", nil)
	if err != nil {
		return nil, "", err
	}
	if code == http.StatusNotFound {
		return nil, "", ErrNotFound
	}
	if code/100 != 2 {
		return nil, "", fmt.Errorf("%w: attachment %d", ErrUpstream, code)
	}
	var att struct {
		ContentBytes string `json:"contentBytes"`
		ContentType  string `json:"contentType"`
	}
	if err := json.Unmarshal(b, &att); err != nil {
		return nil, "", err
	}
	raw, err := base64.StdEncoding.DecodeString(att.ContentBytes)
	if err != nil {
		return nil, "", err
	}
	ct := att.ContentType
	if ct == "" {
		ct = "application/octet-stream"
	}
	return raw, ct, nil
}

// SearchContacts searches the user's Outlook contacts by display name or email address.
func (s *Service) SearchContacts(ctx context.Context, acctID, q string) ([]Address, error) {
	q = strings.ToLower(strings.TrimSpace(q))
	if len(q) < 2 {
		return []Address{}, nil
	}
	code, b, err := s.graphDo(ctx, acctID, http.MethodGet, "/me/contacts?$top=50&$select=displayName,emailAddresses", nil, "", nil)
	if err != nil {
		return nil, err
	}
	if code/100 != 2 {
		return []Address{}, nil
	}
	var res struct {
		Value []struct {
			DisplayName    string           `json:"displayName"`
			EmailAddresses []graphEmailAddr `json:"emailAddresses"`
		} `json:"value"`
	}
	if json.Unmarshal(b, &res) != nil {
		return []Address{}, nil
	}
	out := []Address{}
	for _, c := range res.Value {
		for _, ea := range c.EmailAddresses {
			email := strings.ToLower(strings.TrimSpace(ea.Address))
			if email == "" {
				continue
			}
			name := strings.TrimSpace(c.DisplayName)
			if name == "" {
				name = strings.TrimSpace(ea.Name)
			}
			if strings.Contains(strings.ToLower(name), q) || strings.Contains(email, q) {
				out = append(out, Address{Name: name, Email: email})
				if len(out) >= 10 {
					return out, nil
				}
			}
		}
	}
	return out, nil
}

// SendMIME sends a base64url-encoded RFC 822 MIME message via Microsoft Graph POST /me/sendMail.
func (s *Service) SendMIME(ctx context.Context, acctID, rawB64url string) error {
	rawBytes, err := base64.RawURLEncoding.DecodeString(strings.TrimRight(rawB64url, "="))
	if err != nil {
		return ErrInvalid
	}
	stdB64 := base64.StdEncoding.EncodeToString(rawBytes)
	code, _, err := s.graphDo(ctx, acctID, http.MethodPost, "/me/sendMail", []byte(stdB64), "text/plain", nil)
	if err != nil {
		return err
	}
	if code/100 != 2 {
		return fmt.Errorf("%w: sendMail %d", ErrUpstream, code)
	}
	return nil
}
