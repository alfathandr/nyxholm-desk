package auth

import (
	"context"
	"log/slog"
	"net/http"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/config"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/middleware"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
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
	// HasEngine reports whether a user has a trading engine of their own.
	HasEngine func(ctx context.Context, user *db.User) (bool, error)
	// AccessChanged runs after an admin changed the bots or the status of a user.
	AccessChanged func(ctx context.Context, userID string)
	// WhatsAppReady reports whether the OpenWA of the admin can send, SendWhatsApp sends one message through it. The
	// result is "" or the reason why it was not sent.
	WhatsAppReady func(ctx context.Context) bool
	SendWhatsApp  func(ctx context.Context, number, text string) string
	// PhoneChanged runs after a user gave a number, at first with old empty.
	PhoneChanged func(ctx context.Context, userID, old, phone string) error

	registerLimit, codeIPLimit, codeUserLimit *middleware.WindowLimiter
	sending                                   sync.WaitGroup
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
		Users:         &Users{st: st, Passwords: NewPasswords(cost), Lockout: NewLockout(st), Sessions: sessions, tokens: tokens},
		HasEngine:     func(_ context.Context, u *db.User) (bool, error) { return u.Role == string(api.Admin), nil },
		WhatsAppReady: func(context.Context) bool { return false },
		registerLimit: middleware.NewWindowLimiter(middleware.WindowRule{Max: 5, Window: time.Hour}),
		codeIPLimit:   middleware.NewWindowLimiter(middleware.WindowRule{Max: 10, Window: time.Hour}),
		codeUserLimit: middleware.NewWindowLimiter(
			middleware.WindowRule{Max: 3, Window: time.Hour}, middleware.WindowRule{Max: 6, Window: 24 * time.Hour}),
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

// CustomBots is the right to import bots. It covers every bot the user imported.
const CustomBots = string(api.Custom)

// BotAllowed reports whether the rights in granted cover bot.
func BotAllowed(granted []string, bot string) bool {
	if strings.HasPrefix(bot, CustomBots+"_") {
		bot = CustomBots
	}
	return slices.Contains(granted, bot)
}

// MayUseBot reports whether the caller may see and control bot.
func (p Principal) MayUseBot(bot string) bool { return p.User != nil && BotAllowed(p.Bots, bot) }

type principalKey struct{}

// WithPrincipal stores p in ctx and makes the caller the owner of everything done with it.
func WithPrincipal(ctx context.Context, p Principal) context.Context {
	if p.User != nil {
		ctx = owner.With(ctx, p.User.ID)
	}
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
