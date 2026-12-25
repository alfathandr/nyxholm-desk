// Package googleauth runs the OAuth 2.0 authorization-code flow (with PKCE and a single-use state)
// for the owner's primary Google account: scopes openid, email, profile, drive.appdata (blueprint §4.2, §9.1).
package googleauth

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"errors"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"

	"golang.org/x/oauth2"
	"golang.org/x/oauth2/google"
	"google.golang.org/api/idtoken"
	"google.golang.org/api/option"
)

// Scopes requested for the primary (parent) account.
const (
	ScopeDriveAppData = "https://www.googleapis.com/auth/drive.appdata"
)

// Scopes requested per module, incrementally (blueprint §9.1).
const (
	ScopeGmailModify   = "https://www.googleapis.com/auth/gmail.modify"
	ScopeGmailSettings = "https://www.googleapis.com/auth/gmail.settings.basic"
	ScopeContacts      = "https://www.googleapis.com/auth/contacts.readonly"
	ScopeOtherContacts = "https://www.googleapis.com/auth/contacts.other.readonly"
	ScopeCalendar      = "https://www.googleapis.com/auth/calendar"
	ScopeTasks         = "https://www.googleapis.com/auth/tasks"
	ScopeDriveFile     = "https://www.googleapis.com/auth/drive.file"
	// ScopeMailFull is needed only to delete mail permanently (emptying Trash and Spam); requested on demand.
	ScopeMailFull = "https://mail.google.com/"
)

// PrimaryScopes are the minimum scopes for the parent account (Fase 0).
var PrimaryScopes = []string{"openid", "email", "profile", ScopeDriveAppData}

// PlannerScopes extend the parent grant for Calendar, Tasks and Notes (PLAN-xx). They are requested together with the primary
// scopes so that the new refresh token covers everything and replaces the old one.
var PlannerScopes = append(append([]string{}, PrimaryScopes...), ScopeCalendar, ScopeTasks, ScopeDriveFile)

// MailScopes are requested for every Mail account (any Google account, Workspace or Gmail).
var MailScopes = []string{"openid", "email", "profile", ScopeGmailModify, ScopeGmailSettings, ScopeContacts, ScopeOtherContacts}

// StartOptions describe one authorization.
type StartOptions struct {
	// Purpose is returned in the Result (primary, planner, mail).
	Purpose string
	// Scopes to request (default PrimaryScopes). Required scopes must all be granted (default: drive.appdata).
	Scopes, Required []string
	// AnyAccount allows accounts other than the owner (Mail).
	AnyAccount bool
	// Hint pre-selects an account on Google's consent screen.
	Hint string
}

// Errors. None of them carries provider detail (it could contain codes or tokens).
var (
	ErrState     = errors.New("googleauth: invalid or expired state")
	ErrExchange  = errors.New("googleauth: code exchange failed")
	ErrAccount   = errors.New("googleauth: account is not the owner")
	ErrScope     = errors.New("googleauth: required scope was not granted")
	ErrNoRefresh = errors.New("googleauth: google did not return a refresh token")
)

const (
	stateTTL   = 10 * time.Minute
	maxPending = 32
	revokeURL  = "https://oauth2.googleapis.com/revoke"
)

// IDTokenVerifier validates a Google ID token and returns the verified email.
type IDTokenVerifier interface {
	Verify(ctx context.Context, rawIDToken, audience string) (email string, verified bool, err error)
}

type googleVerifier struct{ v *idtoken.Validator }

// NewGoogleVerifier validates ID tokens against Google's certificates, fetched through client.
func NewGoogleVerifier(ctx context.Context, client *http.Client) (IDTokenVerifier, error) {
	v, err := idtoken.NewValidator(ctx, option.WithHTTPClient(client))
	if err != nil {
		return nil, err
	}
	return &googleVerifier{v: v}, nil
}

func (g *googleVerifier) Verify(ctx context.Context, raw, aud string) (string, bool, error) {
	p, err := g.v.Validate(ctx, raw, aud)
	if err != nil {
		return "", false, err
	}
	email, _ := p.Claims["email"].(string)
	verified, _ := p.Claims["email_verified"].(bool)
	return strings.ToLower(email), verified, nil
}

// Config configures the flow.
type Config struct {
	ClientID     string
	ClientSecret string
	RedirectURL  string
	// AllowedEmail is the only account that may be linked (the owner).
	AllowedEmail string
	// Endpoint overrides Google's endpoints (tests).
	Endpoint *oauth2.Endpoint
	// RevokeURL overrides the revocation endpoint (tests).
	RevokeURL string
}

type pending struct {
	verifier string
	created  time.Time
	opts     StartOptions
}

// Flow is the OAuth flow manager.
type Flow struct {
	cfg      oauth2.Config
	allowed  string
	revoke   string
	client   *http.Client
	verifier IDTokenVerifier
	now      func() time.Time

	mu      sync.Mutex
	pending map[string]pending
}

// New returns a Flow. client must be the egress-restricted HTTP client.
func New(c Config, client *http.Client, v IDTokenVerifier) *Flow {
	ep := google.Endpoint
	if c.Endpoint != nil {
		ep = *c.Endpoint
	}
	rv := revokeURL
	if c.RevokeURL != "" {
		rv = c.RevokeURL
	}
	return &Flow{
		cfg:      oauth2.Config{ClientID: c.ClientID, ClientSecret: c.ClientSecret, RedirectURL: c.RedirectURL, Endpoint: ep, Scopes: PrimaryScopes},
		allowed:  strings.ToLower(c.AllowedEmail),
		revoke:   rv,
		client:   client,
		verifier: v,
		now:      time.Now,
		pending:  map[string]pending{},
	}
}

func (f *Flow) ctx(ctx context.Context) context.Context {
	return context.WithValue(ctx, oauth2.HTTPClient, f.client)
}

// Start returns the consent URL for the parent account. `prompt=consent` + `access_type=offline` guarantee a refresh token.
func (f *Flow) Start() (string, error) { return f.StartWith(StartOptions{Purpose: "primary"}) }

// StartWith starts an authorization with explicit scopes (incremental consent per module).
func (f *Flow) StartWith(o StartOptions) (string, error) {
	if len(o.Scopes) == 0 {
		o.Scopes = PrimaryScopes
	}
	if len(o.Required) == 0 {
		o.Required = []string{ScopeDriveAppData}
	}
	if o.Purpose == "" {
		o.Purpose = "primary"
	}
	hint := o.Hint
	if hint == "" && !o.AnyAccount {
		hint = f.allowed
	}
	b := make([]byte, 32)
	if _, err := rand.Read(b); err != nil {
		return "", err
	}
	state := base64.RawURLEncoding.EncodeToString(b)
	verifier := oauth2.GenerateVerifier()

	f.mu.Lock()
	now := f.now()
	for k, p := range f.pending {
		if now.Sub(p.created) > stateTTL {
			delete(f.pending, k)
		}
	}
	if len(f.pending) >= maxPending {
		f.mu.Unlock()
		return "", ErrState
	}
	f.pending[state] = pending{verifier: verifier, created: now, opts: o}
	f.mu.Unlock()

	cfg := f.cfg
	cfg.Scopes = o.Scopes
	opts := []oauth2.AuthCodeOption{
		oauth2.AccessTypeOffline,
		oauth2.SetAuthURLParam("prompt", "consent"),
		oauth2.SetAuthURLParam("include_granted_scopes", "false"),
		oauth2.S256ChallengeOption(verifier),
	}
	if hint != "" {
		opts = append(opts, oauth2.SetAuthURLParam("login_hint", hint))
	}
	return cfg.AuthCodeURL(state, opts...), nil
}

// Result is a completed link.
type Result struct {
	RefreshToken string
	Email        string
	Scopes       []string
	Purpose      string
}

// Complete validates state, exchanges the code, verifies the ID token and the granted scopes.
func (f *Flow) Complete(ctx context.Context, code, state string) (*Result, error) {
	f.mu.Lock()
	p, ok := f.pending[state]
	delete(f.pending, state) // single use, even on failure
	f.mu.Unlock()
	if !ok || f.now().Sub(p.created) > stateTTL {
		return nil, ErrState
	}
	tok, err := f.cfg.Exchange(f.ctx(ctx), code, oauth2.VerifierOption(p.verifier))
	if err != nil {
		return nil, ErrExchange
	}
	raw, _ := tok.Extra("id_token").(string)
	email, verified, err := f.verifier.Verify(ctx, raw, f.cfg.ClientID)
	if err != nil || !verified || (!p.opts.AnyAccount && email != f.allowed) || email == "" {
		f.RevokeQuietly(ctx, tok.RefreshToken, tok.AccessToken) // do not leave a stranger's grant behind
		return nil, ErrAccount
	}
	scope, _ := tok.Extra("scope").(string)
	scopes := strings.Fields(scope)
	for _, need := range p.opts.Required {
		if !contains(scopes, need) {
			f.RevokeQuietly(ctx, tok.RefreshToken, tok.AccessToken)
			return nil, ErrScope
		}
	}
	if tok.RefreshToken == "" {
		return nil, ErrNoRefresh
	}
	return &Result{RefreshToken: tok.RefreshToken, Email: email, Scopes: scopes, Purpose: p.opts.Purpose}, nil
}

// Client returns an HTTP client that authorises requests with an access token refreshed from refreshToken.
func (f *Flow) Client(ctx context.Context, refreshToken string) *http.Client {
	return f.cfg.Client(f.ctx(ctx), &oauth2.Token{RefreshToken: refreshToken})
}

// Revoke revokes a token at Google.
func (f *Flow) Revoke(ctx context.Context, token string) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, f.revoke, strings.NewReader(url.Values{"token": {token}}.Encode()))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	resp, err := f.client.Do(req)
	if err != nil {
		return err
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return errors.New("googleauth: revoke failed")
	}
	return nil
}

// RevokeQuietly revokes the refresh token (preferred) or access token and ignores errors.
func (f *Flow) RevokeQuietly(ctx context.Context, refresh, access string) {
	tok := refresh
	if tok == "" {
		tok = access
	}
	if tok != "" {
		_ = f.Revoke(ctx, tok)
	}
}

func contains(ss []string, s string) bool {
	for _, x := range ss {
		if x == s {
			return true
		}
	}
	return false
}
