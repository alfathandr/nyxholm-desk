// Package aiquota tracks paid AI subscription quotas (Claude, OpenAI Codex, Antigravity, OpenCode Go)
// across multiple accounts per provider. Credentials are stored KEK-sealed in SQLite and never sent to the browser.
package aiquota

import "errors"

// Supported subscription providers.
const (
	ProviderClaude      = "claude"
	ProviderCodex       = "codex"
	ProviderAntigravity = "antigravity"
	ProviderOpenCode    = "opencode"
)

// Dashboard visibility modes per account.
const (
	VisibilityAuto   = "auto"   // show on dashboard only while actively subscribed
	VisibilityPaused = "paused" // manually parked: hidden from dashboard and never polled
	VisibilityAlways = "always" // always show on dashboard regardless of detected tier
)

// Detected subscription lifecycle states.
const (
	SubSubscribed   = "subscribed"
	SubUnsubscribed = "unsubscribed"
	SubAuthError    = "auth_error"
	SubError        = "error"
	SubUnknown      = "unknown"
)

// Auth modes (metadata only; never contains secrets).
const (
	AuthOAuth  = "oauth"
	AuthToken  = "token"
	AuthAPIKey = "api_key"
)

// Window kinds for normalized quota rendering.
const (
	KindSession5h = "session_5h"
	KindWeekly    = "weekly"
	KindMonthly   = "monthly"
	KindModel     = "model"
	KindReserve   = "reserve"
	KindOther     = "other"
)

// Service errors.
var (
	ErrNotFound    = errors.New("aiquota: account not found")
	ErrInvalid     = errors.New("aiquota: invalid request")
	ErrAuth        = errors.New("aiquota: credentials rejected or expired")
	ErrRateLimited = errors.New("aiquota: provider rate limited")
	ErrUpstream    = errors.New("aiquota: provider unavailable")
	ErrOAuthState  = errors.New("aiquota: oauth state unknown or expired")
)

// RateLimitError carries an optional Retry-After duration from the provider.
type RateLimitError struct {
	RetryAfter int // seconds, 0 if unknown
	Message    string
}

func (e *RateLimitError) Error() string {
	if e.Message != "" {
		return e.Message
	}
	return ErrRateLimited.Error()
}

func (e *RateLimitError) Unwrap() error { return ErrRateLimited }

// AuthError carries a sanitized, user-safe OAuth or credential rejection detail (never tokens/secrets).
type AuthError struct {
	Code    string
	Message string
}

func (e *AuthError) Error() string {
	if e.Message != "" {
		return e.Message
	}
	return ErrAuth.Error()
}

func (e *AuthError) Unwrap() error { return ErrAuth }

// Credentials holds the KEK-sealed provider secrets for one account. Never serialized to HTTP responses.
type Credentials struct {
	AccessToken  string `json:"accessToken,omitempty"`
	RefreshToken string `json:"refreshToken,omitempty"`
	ExpiresAt    int64  `json:"expiresAt,omitempty"`    // unix seconds
	AccountID    string `json:"accountId,omitempty"`    // e.g. chatgpt-account-id or Google project id
	APIKey       string `json:"apiKey,omitempty"`       // OpenCode Go key
	ClientID     string `json:"clientId,omitempty"`     // optional custom OAuth client id
	ClientSecret string `json:"clientSecret,omitempty"` // optional OAuth client secret (Google Desktop OAuth)
	UserAgent    string `json:"userAgent,omitempty"`    // optional custom User-Agent override
}

// AuthMode reports the credential kind without revealing secrets.
func (c Credentials) AuthMode(provider string) string {
	if provider == ProviderOpenCode || c.APIKey != "" {
		return AuthAPIKey
	}
	if c.RefreshToken != "" {
		return AuthOAuth
	}
	return AuthToken
}

// QuotaWindow is a single normalized usage window (5h, weekly, monthly, per-model, reserve, or model group).
type QuotaWindow struct {
	Key              string  `json:"key"`
	Label            string  `json:"label"`
	Group            string  `json:"group,omitempty"`
	Kind             string  `json:"kind"`
	UsedPercent      float64 `json:"usedPercent"`
	RemainingPercent float64 `json:"remainingPercent"`
	WindowSeconds    int64   `json:"windowSeconds,omitempty"`
	ResetsAt         int64   `json:"resetsAt,omitempty"` // unix seconds; 0 when untouched or unknown
	Untouched        bool    `json:"untouched,omitempty"`
	LimitReached     bool    `json:"limitReached,omitempty"`
	Description      string  `json:"description,omitempty"`
}

// ExtraDetail is best-effort provider-specific metadata shown on the dedicated AI Quotas page.
type ExtraDetail struct {
	Key   string `json:"key"`
	Label string `json:"label"`
	Value string `json:"value"`
	Tone  string `json:"tone,omitempty"` // neutral | info | success | warning | danger
}

// Snapshot is the latest normalized quota reading for one account (zero secrets).
type Snapshot struct {
	Plan       string        `json:"plan,omitempty"`
	Subscribed bool          `json:"subscribed"`
	Windows    []QuotaWindow `json:"windows"`
	Extras     []ExtraDetail `json:"extras,omitempty"`
	FetchedAt  int64         `json:"fetchedAt"`
}

// AccountView is the safe browser-facing representation of one AI subscription account.
type AccountView struct {
	ID                 string    `json:"id"`
	Provider           string    `json:"provider"`
	Label              string    `json:"label"`
	Color              string    `json:"color"`
	AuthMode           string    `json:"authMode"`
	HasRefreshToken    bool      `json:"hasRefreshToken"`
	Visibility         string    `json:"visibility"`
	RenewsAt           int64     `json:"renewsAt"`
	AlertThreshold     int       `json:"alertThreshold"`
	AlertOnReset       bool      `json:"alertOnReset"`
	SubscriptionStatus string    `json:"subscriptionStatus"`
	PlanName           string    `json:"planName"`
	ShowOnDashboard    bool      `json:"showOnDashboard"`
	Snapshot           *Snapshot `json:"snapshot,omitempty"`
	LastCheckedAt      int64     `json:"lastCheckedAt"`
	LastOkAt           int64     `json:"lastOkAt"`
	LastError          string    `json:"lastError"`
	BackoffUntil       int64     `json:"backoffUntil"`
	Position           int       `json:"position"`
	CreatedAt          int64     `json:"createdAt"`
}

// HistoryPoint is one recorded utilization sample for charting on the detail page.
type HistoryPoint struct {
	At         int64   `json:"at"`
	PrimaryPct float64 `json:"primaryPct"` // -1 if unavailable
	WeeklyPct  float64 `json:"weeklyPct"`  // -1 if unavailable
}

// Spec is the input payload for creating or updating an account.
type Spec struct {
	ID             string       `json:"id,omitempty"`
	Provider       string       `json:"provider"`
	Label          string       `json:"label"`
	Color          string       `json:"color,omitempty"`
	Visibility     string       `json:"visibility,omitempty"`
	RenewsAt       int64        `json:"renewsAt,omitempty"`
	AlertThreshold *int         `json:"alertThreshold,omitempty"`
	AlertOnReset   *bool        `json:"alertOnReset,omitempty"`
	PendingID      string       `json:"pendingId,omitempty"` // server-side PKCE token reference
	RawCredential  string       `json:"rawCredential,omitempty"`
	Credentials    *Credentials `json:"credentials,omitempty"`
}

// PatchSpec updates non-secret settings (visibility, alerts, renewal date, label, color) without touching credentials.
type PatchSpec struct {
	Label          *string `json:"label,omitempty"`
	Color          *string `json:"color,omitempty"`
	Visibility     *string `json:"visibility,omitempty"`
	RenewsAt       *int64  `json:"renewsAt,omitempty"`
	AlertThreshold *int    `json:"alertThreshold,omitempty"`
	AlertOnReset   *bool   `json:"alertOnReset,omitempty"`
}

// TestResult is returned by POST /v1/ai-quotas/test.
type TestResult struct {
	OK         bool      `json:"ok"`
	LatencyMs  int64     `json:"latencyMs"`
	Subscribed bool      `json:"subscribed"`
	Plan       string    `json:"plan,omitempty"`
	Snapshot   *Snapshot `json:"snapshot,omitempty"`
	Error      string    `json:"error,omitempty"`
}

// OAuthStartResult is returned by POST /v1/ai-quotas/oauth/start.
type OAuthStartResult struct {
	State             string `json:"state"`
	AuthorizeURL      string `json:"authorizeUrl"`
	RedirectURI       string `json:"redirectUri"`
	Provider          string `json:"provider"`
	NeedsClientSecret bool   `json:"needsClientSecret,omitempty"`
}

// OAuthExchangeResult is returned by POST /v1/ai-quotas/oauth/exchange.
// Plaintext tokens stay inside the gateway behind PendingID and never reach the browser.
type OAuthExchangeResult struct {
	PendingID   string    `json:"pendingId"`
	Provider    string    `json:"provider"`
	AccountHint string    `json:"accountHint,omitempty"`
	HasRefresh  bool      `json:"hasRefresh"`
	Preview     *Snapshot `json:"preview,omitempty"`
	ProbeError  string    `json:"probeError,omitempty"`
}

// Endpoints holds upstream URLs for all four providers so tests can point to local httptest servers.
type Endpoints struct {
	ClaudeUsageURL      string
	ClaudeTokenURL      string
	ClaudeAuthorizeURL  string
	CodexUsageURL       string
	CodexTokenURL       string
	CodexAuthorizeURL   string
	AntigravityDailyURL string
	AntigravityProdURL  string
	GoogleTokenURL      string
	GoogleAuthorizeURL  string
	OpenCodeUsageURL    string
}

// DefaultEndpoints returns the live upstream endpoints.
func DefaultEndpoints() Endpoints {
	return Endpoints{ // #nosec G101 -- public upstream endpoint URLs, not credentials
		ClaudeUsageURL:      "https://api.anthropic.com/api/oauth/usage",
		ClaudeTokenURL:      "https://platform.claude.com/v1/oauth/token",
		ClaudeAuthorizeURL:  "https://claude.ai/oauth/authorize",
		CodexUsageURL:       "https://chatgpt.com/backend-api/wham/usage",
		CodexTokenURL:       "https://auth.openai.com/oauth/token",
		CodexAuthorizeURL:   "https://auth.openai.com/oauth/authorize",
		AntigravityDailyURL: "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
		AntigravityProdURL:  "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
		GoogleTokenURL:      "https://oauth2.googleapis.com/token",
		GoogleAuthorizeURL:  "https://accounts.google.com/o/oauth2/v2/auth",
		OpenCodeUsageURL:    "https://opencode.ai/zen/go/v1/usage",
	}
}

// AllowedEgressHosts lists the exact upstream hostnames the aiquota HTTP client may contact.
var AllowedEgressHosts = []string{
	"api.anthropic.com",
	"platform.claude.com",
	"console.anthropic.com",
	"chatgpt.com",
	"auth.openai.com",
	"daily-cloudcode-pa.googleapis.com",
	"cloudcode-pa.googleapis.com",
	"oauth2.googleapis.com",
	"opencode.ai",
}

// ValidProvider reports whether p is one of the 4 supported providers.
func ValidProvider(p string) bool {
	switch p {
	case ProviderClaude, ProviderCodex, ProviderAntigravity, ProviderOpenCode:
		return true
	}
	return false
}

// ValidVisibility reports whether v is a valid dashboard visibility mode.
func ValidVisibility(v string) bool {
	switch v {
	case VisibilityAuto, VisibilityPaused, VisibilityAlways:
		return true
	}
	return false
}

// ShouldShowOnDashboard decides whether an account is displayed on the dashboard widget.
func ShouldShowOnDashboard(visibility, subStatus string) bool {
	switch visibility {
	case VisibilityPaused:
		return false
	case VisibilityAlways:
		return true
	default: // auto
		return subStatus == SubSubscribed
	}
}
