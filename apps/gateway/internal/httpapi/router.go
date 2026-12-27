// Package httpapi wires the gateway's HTTP surface.
//
// Routing is deny-by-default (blueprint §10.2 A01): any path that is not registered returns a 404
// Problem Details response, and /v1 operations are only reachable through the generated, schema-validated
// strict handler (added with each feature).
package httpapi

import (
	"log/slog"
	"net/http"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/config"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/middleware"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

// Deps are the dependencies handlers need.
type Deps struct {
	Config *config.Config
	Log    *slog.Logger
	// V1 serves everything under /v1 (generated strict server wrapped by auth middleware). nil = none registered yet.
	V1 http.Handler
	// WA serves /v1/wa/* (OpenWA connection and allowlisted proxy). nil = none.
	WA http.Handler
	// Extra holds further session-gated routes by mux pattern (e.g. "GET /v1/trading/fx").
	Extra map[string]http.Handler
	// Hermes serves /v1/hermes/* (Hermes Agent profiles, allowlisted proxy, and SSE chat). nil = none.
	Hermes http.Handler
	// TradingWS serves GET /v1/trading/ws (one-time ticket WebSocket relay to trading-engine). nil = none.
	TradingWS http.Handler
	// TradingChat serves POST /v1/trading/chat/stream (unbuffered SSE chat proxy to trading-engine). nil = none.
	TradingChat http.Handler
}

// NewRouter returns the root handler with the full middleware chain.
func NewRouter(d Deps) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", healthz)
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, r *http.Request) { problem.MethodNotAllowed(w, r, "GET, HEAD") })
	if d.V1 != nil {
		mux.Handle("/v1/", d.V1)
	}
	if d.TradingWS != nil {
		mux.Handle("GET /v1/trading/ws", d.TradingWS)
	}
	if d.TradingChat != nil {
		mux.Handle("POST /v1/trading/chat/stream", d.TradingChat)
	}
	if d.WA != nil {
		mux.Handle("/v1/wa/", d.WA)
	}
	if d.Hermes != nil {
		mux.Handle("/v1/hermes/", d.Hermes)
	}
	for pat, h := range d.Extra {
		mux.Handle(pat, h)
	}
	mux.HandleFunc("/", problem.NotFound)

	baseLim := middleware.NewLimiter(60, 2000)
	return middleware.Chain(mux,
		middleware.RequestID(),
		middleware.Recover(d.Log),
		middleware.AccessLog(d.Log),
		middleware.SecurityHeaders(),
		middleware.RateLimit(baseLim, 2000),
		middleware.Compress(),
		middleware.MaxBody(2<<20),
		middleware.CrossOrigin(d.Config.AppOrigin, d.Config.ExtraOrigins),
	)
}

// healthz is public and carries no data (blueprint §2.3).
func healthz(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	_, _ = w.Write([]byte(`{"status":"ok"}`))
}
