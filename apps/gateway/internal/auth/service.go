package auth

import (
	"context"
	"log/slog"
	"net/http"
	"slices"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/config"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

// Cookie names. Both are HttpOnly, SameSite=Strict and scoped to /v1/auth (ADR-0003).
const (
	refreshCookie = "nx_rt"
	deviceCookie  = "nx_dev" // marks a browser that signed in before; it grants nothing by itself
	cookiePath    = "/v1/auth"
)

// Service bundles everything the auth HTTP layer needs.
type Service struct {
	Cfg      *config.Config
	Tokens   *Tokens
	Sessions *Sessions
	Users    *Users
	Audit    *audit.Recorder
	Log      *slog.Logger
	// HasEngine reports whether the caller has a trading engine of their own. Only the admin has one until
	// engines run per user, and nobody may reach the engine of somebody else.
	HasEngine func(Principal) bool
}

// NewService wires the auth layer. A zero cost means DefaultCost.
func NewService(cfg *config.Config, st *store.Store, rec *audit.Recorder, log *slog.Logger, cost Cost) (*Service, error) {
	tokens, err := NewTokens(cfg.KEK)
	if err != nil {
		return nil, err
	}
	sessions := NewSessions(st, tokens)
	return &Service{
		Cfg: cfg, Tokens: tokens, Sessions: sessions, Audit: rec, Log: log,
		Users:     &Users{st: st, Passwords: NewPasswords(cost), Lockout: NewLockout(st), Sessions: sessions},
		HasEngine: Principal.IsAdmin,
	}, nil
}

// Principal is the authenticated caller, stored in the request context. The zero value is a guest.
type Principal struct {
	Email   string
	User    *db.User
	Session *db.Session
	Bots    []string
}

// SessionID returns the session id or "".
func (p Principal) SessionID() string {
	if p.Session == nil {
		return ""
	}
	return p.Session.ID
}

// IsAdmin reports whether the caller has the admin role.
func (p Principal) IsAdmin() bool { return p.User != nil && p.User.Role == string(api.Admin) }

// MayUseBot reports whether the caller may see and control bot.
func (p Principal) MayUseBot(bot string) bool { return p.User != nil && slices.Contains(p.Bots, bot) }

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

func (s *Service) setCookie(w http.ResponseWriter, name, value string, maxAge time.Duration) {
	http.SetCookie(w, &http.Cookie{
		Name: name, Value: value, Path: cookiePath, MaxAge: int(maxAge.Seconds()),
		// Secure is always on: browsers also accept Secure cookies on http://localhost for development.
		HttpOnly: true, Secure: true, SameSite: http.SameSiteStrictMode,
	})
}

func (s *Service) clearCookie(w http.ResponseWriter, name string) {
	s.setCookie(w, name, "", -time.Second)
}

func bearer(r *http.Request) string {
	h := r.Header.Get("Authorization")
	if len(h) > 7 && strings.EqualFold(h[:7], "bearer ") {
		return strings.TrimSpace(h[7:])
	}
	return ""
}
