package auth

import (
	"context"
	"log/slog"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/config"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

// Cookie names. Both are HttpOnly, SameSite=Strict and scoped to /v1/auth (ADR-0003).
const (
	refreshCookie  = "nx_rt"
	ceremonyCookie = "nx_wa"
	cookiePath     = "/v1/auth"
)

// VaultInfo lets auth report onboarding state without depending on the vault package.
type VaultInfo interface {
	Initialized(ctx context.Context) bool
}

// GoogleInfo reports whether the owner's Google account is linked.
type GoogleInfo interface {
	Linked(ctx context.Context) bool
}

// EscrowInfo reports whether this gateway already holds the vault's escrow public key.
type EscrowInfo interface {
	Registered(ctx context.Context) bool
}

// Service bundles everything the auth HTTP layer needs.
type Service struct {
	Cfg      *config.Config
	Access   *AccessVerifier
	Tokens   *Tokens
	Sessions *Sessions
	Passkeys *Passkeys
	Lockout  *Lockout
	Audit    *audit.Recorder
	Log      *slog.Logger
	Vault    VaultInfo  // optional
	Google   GoogleInfo // optional
	Escrow   EscrowInfo // optional

	regMu      sync.Mutex // serialises "is this the first passkey?" decisions
	deviceMu   sync.Mutex
	deviceReqs map[string]*deviceRequest
	deviceNow  func() time.Time
}

// Principal is the authenticated caller, stored in the request context.
type Principal struct {
	Email   string
	Session *db.Session // nil until a Nyxholm session is verified
}

// SessionID returns the session id or "".
func (p Principal) SessionID() string {
	if p.Session == nil {
		return ""
	}
	return p.Session.ID
}

type principalKey struct{}

// WithPrincipal stores p in ctx.
func WithPrincipal(ctx context.Context, p Principal) context.Context {
	return context.WithValue(ctx, principalKey{}, p)
}

// PrincipalFrom returns the principal stored by the gates.
func PrincipalFrom(ctx context.Context) (Principal, bool) {
	p, ok := ctx.Value(principalKey{}).(Principal)
	return p, ok
}

func (s *Service) setCookie(w http.ResponseWriter, name, value string, maxAge int) {
	http.SetCookie(w, &http.Cookie{
		Name: name, Value: value, Path: cookiePath, MaxAge: maxAge,
		// Secure is always on: browsers also accept Secure cookies on http://localhost for development.
		HttpOnly: true, Secure: true, SameSite: http.SameSiteStrictMode,
	})
}

func bearer(r *http.Request) string {
	h := r.Header.Get("Authorization")
	if len(h) > 7 && strings.EqualFold(h[:7], "bearer ") {
		return strings.TrimSpace(h[7:])
	}
	return ""
}
