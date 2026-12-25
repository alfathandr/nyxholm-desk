package aiquota

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// Public PKCE OAuth client configurations matching the official CLI flows (no client secrets).
type oauthConfig struct {
	ClientID    string
	RedirectURI string
	Scopes      string
	Authorize   func(Endpoints) string
	Token       func(Endpoints) string
	JSONToken   bool // Anthropic expects JSON token exchange; OpenAI/Google use form-urlencoded
}

const (
	// Public PKCE client IDs for CLI interactive login flows (no embedded secrets).
	defaultClaudeClientID      = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
	defaultClaudeRedirectURI   = "https://console.anthropic.com/oauth/code/callback"
	defaultCodexClientID       = "app_EMoamEEZ73f0CkXaXp7hrann"
	defaultCodexRedirectURI    = "http://localhost:1455/auth/callback"
	defaultAntigravityClientID = "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com" // #nosec G101 -- public PKCE OAuth client ID, not a secret
	defaultAntigravityRedirect = "http://localhost:51121/oauth-callback"
)

func providerOAuthConfig(provider string) (oauthConfig, bool) {
	switch provider {
	case ProviderClaude:
		return oauthConfig{
			ClientID:    defaultClaudeClientID,
			RedirectURI: defaultClaudeRedirectURI,
			Scopes:      "org:create_api_key user:profile user:inference",
			Authorize:   func(e Endpoints) string { return e.ClaudeAuthorizeURL },
			Token:       func(e Endpoints) string { return e.ClaudeTokenURL },
			JSONToken:   true,
		}, true
	case ProviderCodex:
		return oauthConfig{
			ClientID:    defaultCodexClientID,
			RedirectURI: defaultCodexRedirectURI,
			Scopes:      "openid profile email offline_access",
			Authorize:   func(e Endpoints) string { return e.CodexAuthorizeURL },
			Token:       func(e Endpoints) string { return e.CodexTokenURL },
		}, true
	case ProviderAntigravity:
		return oauthConfig{
			ClientID:    defaultAntigravityClientID,
			RedirectURI: defaultAntigravityRedirect,
			Scopes:      "https://www.googleapis.com/auth/cloud-platform https://www.googleapis.com/auth/userinfo.email openid",
			Authorize:   func(e Endpoints) string { return e.GoogleAuthorizeURL },
			Token:       func(e Endpoints) string { return e.GoogleTokenURL },
		}, true
	default:
		return oauthConfig{}, false
	}
}

type oauthSession struct {
	Provider     string
	ClientID     string
	ClientSecret string
	RedirectURI  string
	Verifier     string
	CreatedAt    time.Time
}

type pendingCred struct {
	Provider  string
	Creds     Credentials
	Snapshot  *Snapshot
	CreatedAt time.Time
}

func randomToken(n int) (string, error) {
	b := make([]byte, n)
	if _, err := rand.Read(b); err != nil {
		return "", err
	}
	return base64.RawURLEncoding.EncodeToString(b), nil
}

func pkceChallenge(verifier string) string {
	sum := sha256.Sum256([]byte(verifier))
	return base64.RawURLEncoding.EncodeToString(sum[:])
}

// StartOAuth begins a standalone PKCE OAuth session so each connected account gets its own refresh token
// isolated from local laptop CLIs.
func (s *Service) StartOAuth(provider, customClientID string) (OAuthStartResult, error) {
	return s.StartOAuthWithSecret(provider, customClientID, "")
}

// StartOAuthWithSecret begins a standalone PKCE OAuth session with optional custom client ID and secret.
func (s *Service) StartOAuthWithSecret(provider, customClientID, customClientSecret string) (OAuthStartResult, error) {
	cfg, ok := providerOAuthConfig(provider)
	if !ok {
		return OAuthStartResult{}, ErrInvalid
	}
	clientID := strings.TrimSpace(customClientID)
	clientSecret := strings.TrimSpace(customClientSecret)
	if clientID == "" {
		if provider == ProviderAntigravity && strings.TrimSpace(s.AntigravityClientID) != "" {
			clientID = strings.TrimSpace(s.AntigravityClientID)
		} else {
			clientID = cfg.ClientID
		}
	}
	if clientSecret == "" && provider == ProviderAntigravity {
		clientSecret = strings.TrimSpace(s.AntigravityClientSecret)
	}
	state, err := randomToken(24)
	if err != nil {
		return OAuthStartResult{}, err
	}
	verifier, err := randomToken(32)
	if err != nil {
		return OAuthStartResult{}, err
	}

	s.mu.Lock()
	now := s.Now()
	for k, v := range s.oauth {
		if now.Sub(v.CreatedAt) > 15*time.Minute {
			delete(s.oauth, k)
		}
	}
	if len(s.oauth) >= 32 {
		s.mu.Unlock()
		return OAuthStartResult{}, ErrInvalid
	}
	s.oauth[state] = oauthSession{
		Provider:     provider,
		ClientID:     clientID,
		ClientSecret: clientSecret,
		RedirectURI:  cfg.RedirectURI,
		Verifier:     verifier,
		CreatedAt:    now,
	}
	s.mu.Unlock()

	q := url.Values{}
	q.Set("response_type", "code")
	q.Set("client_id", clientID)
	q.Set("redirect_uri", cfg.RedirectURI)
	q.Set("scope", cfg.Scopes)
	q.Set("state", state)
	q.Set("code_challenge", pkceChallenge(verifier))
	q.Set("code_challenge_method", "S256")
	switch provider {
	case ProviderClaude:
		q.Set("code", "true")
	case ProviderCodex:
		q.Set("id_token_add_organizations", "true")
		q.Set("codex_cli_simplified_flow", "true")
	case ProviderAntigravity:
		q.Set("access_type", "offline")
		q.Set("prompt", "consent")
	}
	authURL := cfg.Authorize(s.Endpoints) + "?" + q.Encode()
	return OAuthStartResult{
		State:             state,
		AuthorizeURL:      authURL,
		RedirectURI:       cfg.RedirectURI,
		Provider:          provider,
		NeedsClientSecret: provider == ProviderAntigravity && clientSecret == "",
	}, nil
}

// extractAuthCode parses a pasted full redirect URL, a "code#state" string (Claude callback page), or a bare code.
func extractAuthCode(input string) (code, state string) {
	raw := strings.TrimSpace(input)
	if raw == "" {
		return "", ""
	}
	if strings.HasPrefix(raw, "http://") || strings.HasPrefix(raw, "https://") {
		if u, err := url.Parse(raw); err == nil {
			q := u.Query()
			if c := strings.TrimSpace(q.Get("code")); c != "" {
				return c, strings.TrimSpace(q.Get("state"))
			}
		}
	}
	if c, st, ok := strings.Cut(raw, "#"); ok {
		return strings.TrimSpace(c), strings.TrimSpace(st)
	}
	return raw, ""
}

// ExchangeOAuth exchanges a user-pasted OAuth callback URL or authorization code for tokens,
// probes the quota endpoint for an immediate preview, and stores the tokens server-side behind a pendingId.
func (s *Service) ExchangeOAuth(ctx context.Context, state, input string) (OAuthExchangeResult, error) {
	return s.ExchangeOAuthWithSecret(ctx, state, input, "")
}

// ExchangeOAuthWithSecret exchanges an OAuth callback URL/code with an optional per-request clientSecret
// (required by Google Desktop OAuth clients such as Antigravity when no server env secret is configured).
func (s *Service) ExchangeOAuthWithSecret(ctx context.Context, state, input, clientSecret string) (OAuthExchangeResult, error) {
	code, embeddedState := extractAuthCode(input)
	if code == "" {
		return OAuthExchangeResult{}, ErrInvalid
	}
	state = strings.TrimSpace(state)
	if state == "" {
		state = embeddedState
	}

	s.mu.Lock()
	sess, ok := s.oauth[state]
	s.mu.Unlock()
	if !ok || s.Now().Sub(sess.CreatedAt) > 15*time.Minute {
		return OAuthExchangeResult{}, ErrOAuthState
	}
	if embeddedState != "" && embeddedState != state {
		return OAuthExchangeResult{}, ErrOAuthState
	}

	if cs := strings.TrimSpace(clientSecret); cs != "" {
		sess.ClientSecret = cs
	}

	cfg, ok := providerOAuthConfig(sess.Provider)
	if !ok {
		return OAuthExchangeResult{}, ErrInvalid
	}
	creds, hint, err := s.exchangeCode(ctx, sess, cfg, code, state)
	if err != nil {
		// Keep the session alive if Google only rejected the request because client_secret was omitted,
		// so the user can enter the Client Secret and click Verify again without re-authenticating.
		var authErr *AuthError
		if !errors.As(err, &authErr) || authErr.Code != "missing_client_secret" {
			s.mu.Lock()
			delete(s.oauth, state)
			s.mu.Unlock()
		}
		return OAuthExchangeResult{}, err
	}
	s.mu.Lock()
	delete(s.oauth, state)
	s.mu.Unlock()

	var preview *Snapshot
	var probeErr string
	if snap, err := s.probe(ctx, sess.Provider, creds); err == nil {
		preview = &snap
	} else {
		probeErr = safeErrMessage(err)
	}

	pendingID, err := randomToken(24)
	if err != nil {
		return OAuthExchangeResult{}, err
	}
	s.mu.Lock()
	now := s.Now()
	for k, v := range s.pending {
		if now.Sub(v.CreatedAt) > 15*time.Minute {
			delete(s.pending, k)
		}
	}
	s.pending[pendingID] = pendingCred{
		Provider:  sess.Provider,
		Creds:     creds,
		Snapshot:  preview,
		CreatedAt: now,
	}
	s.mu.Unlock()

	return OAuthExchangeResult{
		PendingID:   pendingID,
		Provider:    sess.Provider,
		AccountHint: hint,
		HasRefresh:  creds.RefreshToken != "",
		Preview:     preview,
		ProbeError:  probeErr,
	}, nil
}

func (s *Service) consumePending(pendingID, provider string) (Credentials, *Snapshot, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	p, ok := s.pending[pendingID]
	if !ok || s.Now().Sub(p.CreatedAt) > 15*time.Minute || (provider != "" && p.Provider != provider) {
		return Credentials{}, nil, ErrOAuthState
	}
	delete(s.pending, pendingID)
	return p.Creds, p.Snapshot, nil
}

type oauthTokenResponse struct {
	AccessToken  string `json:"access_token"`
	RefreshToken string `json:"refresh_token"`
	IDToken      string `json:"id_token"`
	ExpiresIn    int64  `json:"expires_in"`
	Error        string `json:"error"`
	ErrorDesc    string `json:"error_description"`
}

func classifyOAuthTokenError(provider string, statusCode int, body []byte) error {
	var tr oauthTokenResponse
	_ = json.Unmarshal(body, &tr)
	errCode := strings.ToLower(strings.TrimSpace(tr.Error))
	errDesc := strings.TrimSpace(tr.ErrorDesc)
	lowerDesc := strings.ToLower(errDesc)

	if strings.Contains(lowerDesc, "client_secret") {
		return &AuthError{
			Code: "missing_client_secret",
			Message: "Google Desktop OAuth requires a Client Secret (client_secret is missing). " +
				"Enter the OAuth Client Secret below or configure NYX_ANTIGRAVITY_OAUTH_CLIENT_SECRET on the gateway.",
		}
	}
	switch errCode {
	case "invalid_grant":
		return &AuthError{
			Code:    "invalid_grant",
			Message: "Authorization code expired or already used (invalid_grant). Click Open login page again and paste the fresh callback URL.",
		}
	case "invalid_client":
		return &AuthError{
			Code:    "invalid_client",
			Message: "OAuth Client ID or Client Secret was rejected by the provider (invalid_client).",
		}
	case "redirect_uri_mismatch":
		return &AuthError{
			Code:    "redirect_uri_mismatch",
			Message: "OAuth redirect URI mismatch (redirect_uri_mismatch).",
		}
	}
	if errCode != "" {
		if errDesc != "" && len(errDesc) <= 140 {
			return &AuthError{
				Code:    errCode,
				Message: fmt.Sprintf("OAuth rejected (%s: %s)", errCode, errDesc),
			}
		}
		return &AuthError{
			Code:    errCode,
			Message: fmt.Sprintf("OAuth rejected (%s)", errCode),
		}
	}
	return fmt.Errorf("%w: %s token exchange HTTP %d", ErrAuth, provider, statusCode)
}

func (s *Service) exchangeCode(ctx context.Context, sess oauthSession, cfg oauthConfig, code, state string) (Credentials, string, error) {
	tokenURL := cfg.Token(s.Endpoints)
	var req *http.Request
	var err error
	if cfg.JSONToken {
		payload := map[string]string{
			"grant_type":    "authorization_code",
			"code":          code,
			"state":         state,
			"client_id":     sess.ClientID,
			"redirect_uri":  sess.RedirectURI,
			"code_verifier": sess.Verifier,
		}
		if sess.ClientSecret != "" {
			payload["client_secret"] = sess.ClientSecret
		}
		b, _ := json.Marshal(payload)
		req, err = http.NewRequestWithContext(ctx, http.MethodPost, tokenURL, bytes.NewReader(b))
		if err == nil {
			req.Header.Set("Content-Type", "application/json")
		}
	} else {
		form := url.Values{}
		form.Set("grant_type", "authorization_code")
		form.Set("code", code)
		form.Set("client_id", sess.ClientID)
		if sess.ClientSecret != "" {
			form.Set("client_secret", sess.ClientSecret)
		}
		form.Set("redirect_uri", sess.RedirectURI)
		form.Set("code_verifier", sess.Verifier)
		req, err = http.NewRequestWithContext(ctx, http.MethodPost, tokenURL, strings.NewReader(form.Encode()))
		if err == nil {
			req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		}
	}
	if err != nil {
		return Credentials{}, "", err
	}
	req.Header.Set("Accept", "application/json")

	resp, err := s.HTTP.Do(req) // #nosec G704 -- destination is constrained by egress allowlist
	if err != nil {
		return Credentials{}, "", fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	defer func() { _ = resp.Body.Close() }()
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return Credentials{}, "", classifyOAuthTokenError(sess.Provider, resp.StatusCode, body)
	}
	var tr oauthTokenResponse
	if err := json.Unmarshal(body, &tr); err != nil || tr.AccessToken == "" {
		return Credentials{}, "", fmt.Errorf("%w: invalid token response", ErrAuth)
	}
	creds := Credentials{
		AccessToken:  tr.AccessToken,
		RefreshToken: tr.RefreshToken,
		ClientID:     sess.ClientID,
		ClientSecret: sess.ClientSecret,
	}
	if tr.ExpiresIn > 0 {
		creds.ExpiresAt = s.Now().Unix() + tr.ExpiresIn
	}
	hint := ""
	if sess.Provider == ProviderCodex {
		if aid, email := extractCodexJWTClaims(tr.AccessToken, tr.IDToken); aid != "" || email != "" {
			creds.AccountID = aid
			hint = email
		}
	} else if sess.Provider == ProviderAntigravity {
		hint = extractEmailFromJWT(tr.IDToken)
	}
	return creds, hint, nil
}

// refreshOAuth exchanges a stored refresh_token for a new access_token (and updated refresh_token if rotated).
func (s *Service) refreshOAuth(ctx context.Context, provider string, cur Credentials) (Credentials, error) {
	if cur.RefreshToken == "" {
		return cur, ErrAuth
	}
	cfg, ok := providerOAuthConfig(provider)
	if !ok {
		return cur, ErrInvalid
	}
	clientID := strings.TrimSpace(cur.ClientID)
	if clientID == "" {
		if provider == ProviderAntigravity && strings.TrimSpace(s.AntigravityClientID) != "" {
			clientID = strings.TrimSpace(s.AntigravityClientID)
		} else {
			clientID = cfg.ClientID
		}
	}
	clientSecret := strings.TrimSpace(cur.ClientSecret)
	if clientSecret == "" && provider == ProviderAntigravity {
		clientSecret = strings.TrimSpace(s.AntigravityClientSecret)
	}
	tokenURL := cfg.Token(s.Endpoints)
	var req *http.Request
	var err error
	if cfg.JSONToken {
		payload := map[string]string{
			"grant_type":    "refresh_token",
			"refresh_token": cur.RefreshToken,
			"client_id":     clientID,
		}
		if clientSecret != "" {
			payload["client_secret"] = clientSecret
		}
		b, _ := json.Marshal(payload)
		req, err = http.NewRequestWithContext(ctx, http.MethodPost, tokenURL, bytes.NewReader(b))
		if err == nil {
			req.Header.Set("Content-Type", "application/json")
		}
	} else {
		form := url.Values{}
		form.Set("grant_type", "refresh_token")
		form.Set("refresh_token", cur.RefreshToken)
		form.Set("client_id", clientID)
		if clientSecret != "" {
			form.Set("client_secret", clientSecret)
		}
		req, err = http.NewRequestWithContext(ctx, http.MethodPost, tokenURL, strings.NewReader(form.Encode()))
		if err == nil {
			req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		}
	}
	if err != nil {
		return cur, err
	}
	req.Header.Set("Accept", "application/json")
	resp, err := s.HTTP.Do(req) // #nosec G704 -- destination is constrained by egress allowlist
	if err != nil {
		return cur, fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	defer func() { _ = resp.Body.Close() }()
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusBadRequest || resp.StatusCode == http.StatusForbidden {
		return cur, classifyOAuthTokenError(provider, resp.StatusCode, body)
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return cur, fmt.Errorf("%w: token refresh HTTP %d", ErrUpstream, resp.StatusCode)
	}
	var tr oauthTokenResponse
	if err := json.Unmarshal(body, &tr); err != nil || tr.AccessToken == "" {
		return cur, ErrAuth
	}
	next := cur
	next.AccessToken = tr.AccessToken
	if tr.RefreshToken != "" {
		next.RefreshToken = tr.RefreshToken
	}
	if tr.ExpiresIn > 0 {
		next.ExpiresAt = s.Now().Unix() + tr.ExpiresIn
	}
	if provider == ProviderCodex && next.AccountID == "" {
		if aid, _ := extractCodexJWTClaims(tr.AccessToken, tr.IDToken); aid != "" {
			next.AccountID = aid
		}
	}
	return next, nil
}

// ParseCredentialPaste accepts either a raw bearer token / API key or pasted JSON credential files
// (~/.claude/.credentials.json, ~/.codex/auth.json, Antigravity acp_token.json / antigravity-accounts.json).
func ParseCredentialPaste(provider, raw string) (Credentials, error) {
	s := strings.TrimSpace(raw)
	if s == "" || len(s) > 32<<10 {
		return Credentials{}, ErrInvalid
	}
	if provider == ProviderOpenCode {
		if !strings.HasPrefix(s, "{") {
			return Credentials{APIKey: s}, nil
		}
		var obj map[string]any
		if err := json.Unmarshal([]byte(s), &obj); err != nil {
			return Credentials{}, ErrInvalid
		}
		key := firstString(obj, "apiKey", "api_key", "key", "token")
		if key == "" {
			return Credentials{}, ErrInvalid
		}
		return Credentials{APIKey: key}, nil
	}

	if !strings.HasPrefix(s, "{") {
		if provider == ProviderAntigravity && strings.HasPrefix(s, "1//") {
			// Google OAuth refresh tokens begin with "1//"
			return Credentials{RefreshToken: s}, nil
		}
		creds := Credentials{AccessToken: s}
		if provider == ProviderCodex {
			if aid, _ := extractCodexJWTClaims(s, ""); aid != "" {
				creds.AccountID = aid
			}
		}
		return creds, nil
	}

	var obj map[string]any
	if err := json.Unmarshal([]byte(s), &obj); err != nil {
		return Credentials{}, ErrInvalid
	}

	var creds Credentials
	switch provider {
	case ProviderClaude:
		// Supports ~/.claude/.credentials.json shape: { "claudeAiOauth": { "accessToken", "refreshToken", "expiresAt" } }
		src := obj
		if nested, ok := obj["claudeAiOauth"].(map[string]any); ok {
			src = nested
		}
		creds.AccessToken = firstString(src, "accessToken", "access_token", "token")
		creds.RefreshToken = firstString(src, "refreshToken", "refresh_token")
		creds.ExpiresAt = normalizeUnixSeconds(firstNumber(src, "expiresAt", "expires_at"))
	case ProviderCodex:
		// Supports ~/.codex/auth.json shape: { "tokens": { "access_token", "refresh_token", "id_token", "account_id" } }
		src := obj
		if nested, ok := obj["tokens"].(map[string]any); ok {
			src = nested
		}
		creds.AccessToken = firstString(src, "access_token", "accessToken", "token")
		creds.RefreshToken = firstString(src, "refresh_token", "refreshToken")
		creds.AccountID = firstString(src, "account_id", "accountId", "chatgpt_account_id")
		idToken := firstString(src, "id_token", "idToken")
		creds.ExpiresAt = normalizeUnixSeconds(firstNumber(src, "expires_at", "expiresAt"))
		if creds.AccountID == "" {
			if aid, _ := extractCodexJWTClaims(creds.AccessToken, idToken); aid != "" {
				creds.AccountID = aid
			}
		}
	case ProviderAntigravity:
		// Supports acp_token.json, Google OAuth JSON, and ~/.config/opencode/antigravity-accounts.json
		src := obj
		if nested, ok := obj["token"].(map[string]any); ok {
			src = nested
		} else if accounts, ok := obj["accounts"].([]any); ok && len(accounts) > 0 {
			if firstAcct, ok2 := accounts[0].(map[string]any); ok2 {
				src = firstAcct
			}
		}
		creds.AccessToken = firstString(src, "access_token", "accessToken", "token")
		creds.RefreshToken = firstString(src, "refresh_token", "refreshToken")
		creds.AccountID = firstString(src, "project_id", "projectId", "managedProjectId", "managed_project_id", "project")
		creds.ClientID = firstString(src, "client_id", "clientId")
		creds.ClientSecret = firstString(src, "client_secret", "clientSecret")
		creds.ExpiresAt = normalizeUnixSeconds(firstNumber(src, "expiry_date", "expires_at", "expiresAt"))
	default:
		return Credentials{}, ErrInvalid
	}

	if creds.AccessToken == "" && creds.RefreshToken == "" {
		return Credentials{}, ErrInvalid
	}
	return creds, nil
}

func decodeJWTPayload(tok string) map[string]any {
	parts := strings.Split(tok, ".")
	if len(parts) < 2 {
		return nil
	}
	b, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return nil
	}
	var m map[string]any
	if json.Unmarshal(b, &m) != nil {
		return nil
	}
	return m
}

func extractCodexJWTClaims(accessToken, idToken string) (accountID, email string) {
	for _, tok := range []string{accessToken, idToken} {
		claims := decodeJWTPayload(tok)
		if claims == nil {
			continue
		}
		if email == "" {
			email = firstString(claims, "email")
		}
		if accountID == "" {
			if authObj, ok := claims["https://api.openai.com/auth"].(map[string]any); ok {
				accountID = firstString(authObj, "chatgpt_account_id", "account_id")
			}
		}
		if accountID == "" {
			accountID = firstString(claims, "chatgpt_account_id", "account_id")
		}
	}
	return accountID, email
}

func extractEmailFromJWT(tok string) string {
	claims := decodeJWTPayload(tok)
	if claims == nil {
		return ""
	}
	return firstString(claims, "email")
}

func firstString(m map[string]any, keys ...string) string {
	for _, k := range keys {
		if v, ok := m[k].(string); ok && strings.TrimSpace(v) != "" {
			return strings.TrimSpace(v)
		}
	}
	return ""
}

func firstNumber(m map[string]any, keys ...string) float64 {
	for _, k := range keys {
		if v, ok := m[k].(float64); ok && v > 0 {
			return v
		}
	}
	return 0
}

func normalizeUnixSeconds(v float64) int64 {
	if v <= 0 {
		return 0
	}
	if v > 1e12 { // milliseconds -> seconds
		return int64(v / 1000)
	}
	return int64(v)
}
