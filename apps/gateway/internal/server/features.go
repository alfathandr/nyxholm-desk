package server

import (
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"net/url"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/engines"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/exnessacct"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/middleware"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/status"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax"
)

// Features implements the authenticated API operations: audit, system status, WhatsApp, Hermes and trading.
type Features struct {
	Auth    *auth.Service
	Audit   *audit.Recorder
	St      *store.Store
	Status  *status.Service
	Log     *slog.Logger
	WA      *wax.Service
	Hermes  *hermesx.Service
	Trading *tradingx.Service
	// Engines knows which user has which engine (nil = trading is not configured).
	Engines *engines.Registry
	// TradingFX converts account-currency amounts to IDR for WhatsApp trade alerts (nil = off).
	TradingFX tradingx.IDRConverter
	// ExnessAcct is the sealed Exness account registry.
	ExnessAcct *exnessacct.Service
	// AppOrigin is the public origin of the web app.
	AppOrigin *url.URL
}

func (f *Features) record(ctx context.Context, action, outcome string, detail map[string]string) {
	f.recordActor(ctx, "", action, outcome, detail)
}

// recordActor writes an audit entry. An empty actor falls back to the session principal's email.
func (f *Features) recordActor(ctx context.Context, actor, action, outcome string, detail map[string]string) {
	ip := ""
	if r := httpctx.Request(ctx); r != nil {
		ip = middleware.ClientIP(r)
	}
	if actor == "" {
		if p, ok := auth.PrincipalFrom(ctx); ok {
			actor = p.Email
		}
	}
	f.Audit.Record(ctx, audit.Entry{Action: action, Outcome: outcome, Actor: actor, IP: ip, Detail: detail})
}

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}
