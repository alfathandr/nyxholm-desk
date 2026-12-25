// Package httpapi wires the gateway's HTTP surface.
//
// Routing is deny-by-default (blueprint §10.2 A01): any path that is not registered returns a 404
// Problem Details response, and /v1 operations are only reachable through the generated, schema-validated
// strict handler (added with each feature).
package httpapi

import (
	"log/slog"
	"net/http"
	"strings"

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
	// Hooks serves /hooks/* (signature-verified webhooks, added in later phases). nil = none.
	Hooks http.Handler
	// WS serves the terminal WebSocket at /v1/ws/ssh (ticket-authenticated, outside the OpenAPI surface).
	WS http.Handler
	// Fwd serves /fwd/<id>/ HTTP exposure of port forwards (already behind the Access gate).
	Fwd http.Handler
	// AI serves POST /v1/ai/stream (Server-Sent Events). nil = none.
	AI http.Handler
	// CF serves /v1/cloudflare/* (token management and the allowlisted API proxy). nil = none.
	CF http.Handler
	// GAPI serves /v1/google/* (allowlisted Google API proxy). nil = none.
	GAPI http.Handler
	// Mail serves /v1/mail/* (outbox, snooze, settings, image proxy). nil = none.
	Mail http.Handler
	// WA serves /v1/wa/* (OpenWA connection and allowlisted proxy). nil = none.
	WA http.Handler
	// Events serves GET /v1/events/stream (SSE). nil = none.
	Events http.Handler
	// GH serves /v1/github/*. nil = none.
	GH http.Handler
	// SSHStream serves POST /v1/ssh/snippets/stream (SSE). nil = none.
	SSHStream http.Handler
	// Extra holds further session-gated routes by mux pattern (e.g. "POST /v1/planner/watch").
	Extra map[string]http.Handler
	// MonFollow serves POST /v1/monitor/logs/follow (SSE). nil = none.
	MonFollow http.Handler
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
	if d.Fwd != nil {
		mux.Handle("/fwd/", d.Fwd)
	}
	if d.WS != nil {
		mux.Handle("GET /v1/ws/ssh", d.WS)
	}
	if d.TradingWS != nil {
		mux.Handle("GET /v1/trading/ws", d.TradingWS)
	}
	if d.TradingChat != nil {
		mux.Handle("POST /v1/trading/chat/stream", d.TradingChat)
	}
	if d.AI != nil {
		mux.Handle("POST /v1/ai/stream", d.AI)
	}
	if d.CF != nil {
		mux.Handle("/v1/cloudflare/", d.CF)
	}
	if d.Mail != nil {
		mux.Handle("/v1/mail/", d.Mail)
	}
	if d.GAPI != nil {
		mux.Handle("/v1/google/", d.GAPI)
	}
	if d.WA != nil {
		mux.Handle("/v1/wa/", d.WA)
	}
	if d.Hermes != nil {
		mux.Handle("/v1/hermes/", d.Hermes)
	}
	if d.SSHStream != nil {
		mux.Handle("POST /v1/ssh/snippets/stream", d.SSHStream)
	}
	if d.MonFollow != nil {
		mux.Handle("POST /v1/monitor/logs/follow", d.MonFollow)
	}
	for pat, h := range d.Extra {
		mux.Handle(pat, h)
	}
	if d.GH != nil {
		mux.Handle("/v1/github/", d.GH)
	}
	if d.Events != nil {
		mux.Handle("GET /v1/events/stream", d.Events)
	}
	if d.Hooks != nil {
		mux.Handle("/hooks/", d.Hooks)
	}
	mux.HandleFunc("/", problem.NotFound)

	// Webhooks authenticate by signature (and /mcp/trading by bearer token), so the browser-origin CSRF check does not apply to them.
	exempt := func(p string) bool { return (len(p) >= 7 && p[:7] == "/hooks/") || p == "/mcp/trading" } // MCP clients authenticate by bearer token and send no Origin

	return middleware.Chain(mux,
		middleware.RequestID(),
		middleware.Recover(d.Log),
		middleware.AccessLog(d.Log),
		middleware.SecurityHeaders(),
		middleware.MaxBodyFunc(bodyLimit), // 2 MiB by default; the vault bundle route allows its own maximum
		middleware.CrossOrigin(d.Config.AppOrigin, d.Config.ExtraOrigins, exempt),
	)
}

// healthz is public and carries no data (blueprint §2.3).
func healthz(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	_, _ = w.Write([]byte(`{"status":"ok"}`))
}

// bodyLimit returns the request body cap for a path.
func bodyLimit(r *http.Request) int64 {
	switch {
	case r.URL.Path == "/v1/vault/bundle":
		return 16 << 20 // drive.MaxBundleBytes
	case strings.HasPrefix(r.URL.Path, "/v1/vault/attachments/"):
		return 11 << 20 // 10 MiB attachment + AEAD overhead
	case strings.HasPrefix(r.URL.Path, "/v1/hermes/"):
		return 24 << 20 // screenshots + multimodal attachments in chat payloads
	case r.URL.Path == "/v1/ai/stream":
		return 24 << 20 // screenshots + multimodal attachments in built-in AI assistant
	case strings.HasPrefix(r.URL.Path, "/v1/sftp/") && strings.HasSuffix(r.URL.Path, "/upload"):
		return 9 << 20 // one 8 MiB chunk
	case strings.HasPrefix(r.URL.Path, "/v1/sftp/") && strings.HasSuffix(r.URL.Path, "/write"):
		return 8 << 20 // an editor save: 5 MiB as base64
	}
	return 2 << 20
}
