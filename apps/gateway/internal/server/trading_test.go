package server

import (
	"bytes"
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/coder/websocket"
	"golang.org/x/oauth2"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/config"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/googlefake"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpapi"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/objstore"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

func newTradingHarness(t *testing.T, tradingURL string, extraOrigins ...string) *harness {
	t.Helper()
	ctx := context.Background()
	st, err := store.Open(ctx, t.TempDir()+"/g.db")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	origin, _ := url.Parse(appOr)
	cfg := &config.Config{
		Env: config.EnvDev, AppOrigin: origin, RPID: rpID, AllowedEmail: email, AccessDisabled: true,
		AccessTeamDomain: "team.cloudflareaccess.com", AccessAUD: "aud", KEK: bytes.Repeat([]byte{7}, 32),
		Version: "0.1.0-test", Build: "abc1234", TradingEngineURL: tradingURL,
		ExtraOrigins: extraOrigins,
	}
	fake := googlefake.New(t)
	log := slog.New(slog.DiscardHandler)
	if testLogSink != nil {
		log = slog.New(slog.NewJSONHandler(testLogSink, &slog.HandlerOptions{Level: slog.LevelDebug}))
	}
	wired, err := Build(ctx, cfg, st, log, Options{
		HTTPClient:       egress.NewPolicy().AllowPrivateForTests().Client(5 * time.Second),
		DriveEndpoint:    fake.URL,
		GoogleEndpoint:   &oauth2.Endpoint{AuthURL: fake.AuthEndpoint(), TokenURL: fake.TokenEndpoint()},
		RevokeURL:        fake.RevokeEndpoint(),
		Verifier:         googlefake.Verifier{Verified: true},
		R2:               objstore.NewMemory(),
		SSHPolicy:        sshx.DialPolicy{AllowLoopback: true},
		PublicHTTP:       egress.NewPolicy("*").AllowPrivateForTests().Client(5 * time.Second),
		TradingEngineURL: tradingURL,
	})
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(httpapi.NewRouter(httpapi.Deps{
		Config: cfg, Log: log,
		V1: wired.V1, WS: wired.WS, TradingWS: wired.TradingWS, TradingChat: wired.TradingChat,
		Fwd: wired.Fwd, Hooks: wired.Hooks, AI: wired.AI, CF: wired.CF, GAPI: wired.GAPI,
		Mail: wired.Mail, WA: wired.WA, Hermes: wired.Hermes, Events: wired.Events, GH: wired.GH,
		SSHStream: wired.SSHStream, MonFollow: wired.MonFollow, Extra: wired.Extra,
	}))
	t.Cleanup(srv.Close)
	return &harness{t: t, srv: srv, st: st, svc: wired.Auth, feat: wired.Features, wired: wired, cookie: map[string]string{}}
}

func TestTradingAuthNoStepUpGates(t *testing.T) {
	h := newHarness(t, true)

	// Unauthenticated request must be rejected by OperationGate.
	if r := h.do("GET", "/v1/trading/status", nil, nil); r.status != 401 {
		t.Fatalf("unauthenticated /v1/trading/status: got %d, want 401 (%s)", r.status, r.body)
	}

	_, access := h.onboard()

	// Unconfigured trading engine returns 503 trading_not_configured.
	if r := h.do("GET", "/v1/trading/status", nil, bearer(access)); r.status != 503 || r.json(t)["code"] != "trading_not_configured" {
		t.Fatalf("authenticated /v1/trading/status: got %d %s, want 503 trading_not_configured", r.status, r.body)
	}

	// Trading actions need only a normal session: no X-StepUp, and no step-up rejection.
	critical := []struct {
		method string
		path   string
		body   any
	}{
		{"PUT", "/v1/trading/mode", map[string]any{"mode": "real"}},
		{"PUT", "/v1/trading/risk-limits", map[string]any{
			"requireStopLoss": true, "maxLotPerTrade": "0.01", "maxOpenPositions": 2,
			"maxDailyLossUsd": "2.00", "maxQuoteAgeMs": 5000,
		}},
		{"POST", "/v1/trading/kill-switch", map[string]any{"reason": "test"}},
	}

	for _, tc := range critical {
		t.Run(tc.method+"_"+tc.path, func(t *testing.T) {
			if r := h.do(tc.method, tc.path, tc.body, bearer(access)); r.status != 503 || r.json(t)["code"] != "trading_not_configured" {
				t.Fatalf("session-only request must pass gate: got %d %s", r.status, r.body)
			}
		})
	}
}

func TestTradingProxyRealModeWSAndSSE(t *testing.T) {
	var mode atomic.Value
	mode.Store("demo_sim")

	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/healthz":
			_, _ = w.Write([]byte(`{"status":"ok"}`))
		case r.URL.Path == "/v1/trading/status" && r.Method == http.MethodGet:
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"mode": mode.Load(), "instrument": "XAUUSD", "exnessConnected": true,
				"marketFeedSource": "exness_ws", "realAccountConfigured": true,
				"autopilotPhase": "off", "haltActive": false,
			})
		case r.URL.Path == "/v1/trading/positions" && r.Method == http.MethodPost:
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusAccepted)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"operationId": "op-123", "status": "accepted", "mode": mode.Load(),
			})
		case r.URL.Path == "/v1/trading/chat/stream" && r.Method == http.MethodPost:
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: {\"delta\":\"XAUUSD bullish\"}\n\ndata: [DONE]\n\n"))
		case r.URL.Path == "/v1/trading/ws":
			c, err := websocket.Accept(w, r, nil)
			if err != nil {
				return
			}
			defer func() { _ = c.CloseNow() }()
			_ = c.Write(r.Context(), websocket.MessageText, []byte(`{"type":"tick","quote":{"bid":"2655.10"}}`))
			_, _, _ = c.Read(r.Context())
		default:
			http.NotFound(w, r)
		}
	}))
	defer engine.Close()

	h := newTradingHarness(t, engine.URL)
	_, access := h.onboard()

	// 1. REST status proxied cleanly
	st := h.do("GET", "/v1/trading/status", nil, bearer(access))
	if st.status != 200 || st.json(t)["mode"] != "demo_sim" {
		t.Fatalf("status proxy failed: %d %s", st.status, st.body)
	}

	// 2. Manual order in demo_sim succeeds without X-StepUp
	orderBody := map[string]any{"side": "buy", "volume": "0.05", "stopLoss": "2645.00"}
	demoOpen := h.do("POST", "/v1/trading/positions", orderBody, bearer(access))
	if demoOpen.status != 202 || demoOpen.json(t)["operationId"] != "op-123" {
		t.Fatalf("demo open failed: %d %s", demoOpen.status, demoOpen.body)
	}

	// 3. Real mode: manual order also succeeds with a plain session (no step-up)
	mode.Store("real")
	realOpen := h.do("POST", "/v1/trading/positions", orderBody, bearer(access))
	if realOpen.status != 202 {
		t.Fatalf("real mode with plain session must pass: %d %s", realOpen.status, realOpen.body)
	}

	// 4. SSE chat stream proxied unbuffered behind SessionGate
	chat := h.do("POST", "/v1/trading/chat/stream", map[string]any{"message": "analisa XAUUSD"}, bearer(access))
	if chat.status != 200 || !strings.Contains(string(chat.body), "XAUUSD bullish") {
		t.Fatalf("SSE chat stream failed: %d %s", chat.status, chat.body)
	}

	// 5. One-time WebSocket ticket -> GET /v1/trading/ws?ticket=... relay + replay block
	tk := h.do("POST", "/v1/trading/ws-ticket", nil, bearer(access))
	if tk.status != 200 {
		t.Fatalf("ws-ticket failed: %d %s", tk.status, tk.body)
	}
	ticket := tk.json(t)["ticket"].(string)
	wsURL := "ws" + strings.TrimPrefix(h.srv.URL, "http") + "/v1/trading/ws?ticket=" + ticket
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	conn, _, err := websocket.Dial(ctx, wsURL, &websocket.DialOptions{
		HTTPHeader: http.Header{"Origin": {appOr}},
	})
	if err != nil {
		t.Fatalf("trading ws dial failed: %v", err)
	}
	_, msg, err := conn.Read(ctx)
	_ = conn.CloseNow()
	if err != nil || !strings.Contains(string(msg), "2655.10") {
		t.Fatalf("trading ws relay mismatch: %q err=%v", string(msg), err)
	}

	// Replay same ticket must be rejected with 401
	if _, resp, err := websocket.Dial(ctx, wsURL, &websocket.DialOptions{
		HTTPHeader: http.Header{"Origin": {appOr}},
	}); err == nil || resp == nil || resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("replayed ws ticket must return 401, got resp=%v err=%v", resp, err)
	}
}

func TestExtraOriginsReachTradingWSButNotSSH(t *testing.T) {
	const extra = "https://alt.example.com"
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/trading/ws" {
			http.NotFound(w, r)
			return
		}
		c, err := websocket.Accept(w, r, nil)
		if err != nil {
			return
		}
		defer func() { _ = c.CloseNow() }()
		_, _, _ = c.Read(r.Context())
	}))
	defer engine.Close()

	const tradingWS, sshWS = "/v1/trading/ws", "/v1/ws/ssh"
	tickets := map[string]string{tradingWS: "/v1/trading/ws-ticket", sshWS: "/v1/ssh/tickets"}
	cases := []struct {
		name   string
		extras []string
		path   string
		origin string
		want   int
	}{
		{"trading app origin", []string{extra}, tradingWS, appOr, http.StatusSwitchingProtocols},
		{"trading listed origin", []string{extra}, tradingWS, extra, http.StatusSwitchingProtocols},
		{"trading unlisted origin", []string{extra}, tradingWS, "https://evil.example", http.StatusForbidden},
		{"trading http variant", []string{extra}, tradingWS, "http://alt.example.com", http.StatusForbidden},
		{"trading subdomain", []string{extra}, tradingWS, "https://x.alt.example.com", http.StatusForbidden},
		{"trading default config", nil, tradingWS, extra, http.StatusForbidden},
		{"ssh app origin", []string{extra}, sshWS, appOr, http.StatusSwitchingProtocols},
		{"ssh listed origin", []string{extra}, sshWS, extra, http.StatusForbidden},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			h := newTradingHarness(t, engine.URL, tc.extras...)
			_, access := h.onboard()
			tk := h.do("POST", tickets[tc.path], nil, bearer(access))
			if tk.status != 200 {
				t.Fatalf("ticket: %d %s", tk.status, tk.body)
			}
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			wsURL := "ws" + strings.TrimPrefix(h.srv.URL, "http") + tc.path + "?ticket=" + tk.json(t)["ticket"].(string)
			conn, resp, err := websocket.Dial(ctx, wsURL, &websocket.DialOptions{HTTPHeader: http.Header{"Origin": {tc.origin}}})
			if conn != nil {
				defer func() { _ = conn.CloseNow() }()
			}
			if resp == nil || resp.StatusCode != tc.want {
				t.Fatalf("got resp=%v err=%v, want status %d", resp, err, tc.want)
			}
		})
	}
}

func TestTradingHermesBlockAndNoStepUpHeader(t *testing.T) {
	// Non-trading Hermes modules MUST NEVER access /v1/trading/*
	for _, mod := range []string{"infra", "platforms", "mail", "whatsapp", "workspace", "business"} {
		if _, ok := allowedModulePath(mod, "/v1/trading/positions"); ok {
			t.Fatalf("expected /v1/trading/positions to be blocked in allowedModulePath(%q)", mod)
		}
		if _, ok := allowedModulePath(mod, "/v1/trading/mode"); ok {
			t.Fatalf("expected /v1/trading/mode to be blocked in allowedModulePath(%q)", mod)
		}
	}
	// Authorized `trading` module allows trading desk endpoints while keeping AI/WS routes blocked
	if _, ok := allowedModulePath("trading", "/v1/trading/positions"); !ok {
		t.Fatalf("expected /v1/trading/positions to be allowed for trading module")
	}
	for _, sensitive := range []string{"/v1/trading/ai/config", "/v1/trading/ws", "/v1/trading/ws-ticket", "/v1/trading/chat/stream"} {
		if _, ok := allowedModulePath("trading", sensitive); ok {
			t.Fatalf("expected %s to remain blocked even for trading module", sensitive)
		}
	}

	// The gateway never forwards any X-Nyx-StepUp-Verified header (client-supplied or otherwise).
	var gotHeader atomic.Value
	gotHeader.Store("")
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/healthz":
			_, _ = w.Write([]byte(`{"status":"ok"}`))
		case r.URL.Path == "/v1/trading/positions" && r.Method == http.MethodPost:
			gotHeader.Store(r.Header.Get("X-Nyx-StepUp-Verified") + r.Header.Get("X-StepUp"))
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusAccepted)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"operationId": "op-plain", "status": "accepted", "mode": "real",
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer engine.Close()

	h := newTradingHarness(t, engine.URL)
	_, access := h.onboard()
	orderBody := map[string]any{"side": "buy", "volume": "0.05", "stopLoss": "2645.00"}
	res := h.do("POST", "/v1/trading/positions", orderBody, map[string]string{
		"Authorization":         "Bearer " + access,
		"X-Nyx-StepUp-Verified": "passkey",
	})
	if res.status != 202 || res.json(t)["operationId"] != "op-plain" {
		t.Fatalf("plain session order failed: %d %s", res.status, res.body)
	}
	if v := gotHeader.Load().(string); v != "" {
		t.Fatalf("no step-up header may be forwarded to engine, got %q", v)
	}
}

func TestTradingAutopilotProxy(t *testing.T) {
	var mode atomic.Value
	mode.Store("demo_sim")

	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.URL.Path == "/healthz":
			_, _ = w.Write([]byte(`{"status":"ok"}`))
		case r.URL.Path == "/v1/trading/status" && r.Method == http.MethodGet:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"mode": mode.Load().(string), "instrument": "XAUUSD", "exnessConnected": true,
				"marketFeedSource": "exness_ws", "realAccountConfigured": true,
				"autopilotPhase": "off", "haltActive": false,
			})
		case r.URL.Path == "/v1/trading/autopilot/state" && r.Method == http.MethodGet:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"config":  map[string]any{"enabled": false, "intervalSeconds": 30},
				"running": false, "cyclesCount": 0, "actionsExecutedCount": 0, "recentLogs": []any{},
			})
		case r.URL.Path == "/v1/trading/autopilot/start" && r.Method == http.MethodPost:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"config":  map[string]any{"enabled": true, "intervalSeconds": 25},
				"running": false, "cyclesCount": 0, "actionsExecutedCount": 0, "recentLogs": []any{},
			})
		case r.URL.Path == "/v1/trading/autopilot/stop" && r.Method == http.MethodPost:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"config":  map[string]any{"enabled": false, "intervalSeconds": 25},
				"running": false, "cyclesCount": 0, "actionsExecutedCount": 0, "recentLogs": []any{},
			})
		case r.URL.Path == "/v1/trading/autopilot/journal" && r.Method == http.MethodGet:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"mode":    mode.Load().(string),
				"summary": map[string]any{"totalTrades": 1, "wins": 1, "losses": 0},
				"entries": []any{map[string]any{"id": "j-1", "outcome": "win"}},
			})
		case r.URL.Path == "/v1/trading/autopilot/audit" && r.Method == http.MethodGet:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"mode":       mode.Load().(string),
				"engineType": r.URL.Query().Get("engineType"),
				"modelName":  r.URL.Query().Get("modelName"),
				"limit":      r.URL.Query().Get("limit"),
			})
		case r.URL.Path == "/v1/trading/autopilot/audit/export" && r.Method == http.MethodGet:
			w.Header().Set("Content-Type", "text/csv; charset=utf-8")
			w.Header().Set("Content-Disposition", `attachment; filename="nyxholm-trading-audit-cycles.csv"`)
			_, _ = w.Write([]byte("id,engineType,scope\nc1," + r.URL.Query().Get("engineType") + "," + r.URL.Query().Get("scope") + "\n"))
		default:
			http.NotFound(w, r)
		}
	}))
	defer engine.Close()

	h := newTradingHarness(t, engine.URL)
	_, access := h.onboard()

	// 1. GET state works with normal session
	st := h.do("GET", "/v1/trading/autopilot/state", nil, bearer(access))
	if st.status != 200 {
		t.Fatalf("GET autopilot state failed: %d %s", st.status, st.body)
	}

	// 1b. GET journal & audit work read-only with normal session
	jr := h.do("GET", "/v1/trading/autopilot/journal?limit=30", nil, bearer(access))
	if jr.status != 200 || jr.json(t)["mode"] != "demo_sim" {
		t.Fatalf("GET autopilot journal failed: %d %s", jr.status, jr.body)
	}
	auReq, _ := http.NewRequest(http.MethodGet, h.srv.URL+"/v1/trading/autopilot/audit?engineType=cli&modelName=codex-cli&limit=50", nil)
	auReq.Header.Set("Authorization", "Bearer "+access)
	auRes, err := http.DefaultClient.Do(auReq)
	if err != nil {
		t.Fatalf("GET autopilot audit failed: %v", err)
	}
	defer func() { _ = auRes.Body.Close() }()
	if auRes.StatusCode != 200 || auRes.Header.Get("Cache-Control") != "no-store" {
		t.Fatalf("unexpected audit status=%d cc=%q", auRes.StatusCode, auRes.Header.Get("Cache-Control"))
	}
	var auBody map[string]any
	if err := json.NewDecoder(auRes.Body).Decode(&auBody); err != nil {
		t.Fatalf("decode audit body: %v", err)
	}
	if auBody["engineType"] != "cli" || auBody["modelName"] != "codex-cli" || auBody["limit"] != "50" {
		t.Fatalf("expected forwarded query params in audit response, got %+v", auBody)
	}

	// 2. Demo mode start succeeds without step-up header
	started := h.do("POST", "/v1/trading/autopilot/start", map[string]any{"intervalSeconds": 25}, bearer(access))
	if started.status != 200 {
		t.Fatalf("demo autopilot start failed: %d %s", started.status, started.body)
	}

	// 3. Real mode start also succeeds with a plain session (no step-up)
	mode.Store("real")
	okRes := h.do("POST", "/v1/trading/autopilot/start", map[string]any{"intervalSeconds": 25}, bearer(access))
	if okRes.status != 200 {
		t.Fatalf("real mode autopilot start failed: status=%d body=%s", okRes.status, okRes.body)
	}

	// 4. Real mode read-only GET journal, audit, and audit/export (CSV) work with a plain session
	jrReal := h.do("GET", "/v1/trading/autopilot/journal?limit=15", nil, bearer(access))
	if jrReal.status != 200 || jrReal.json(t)["mode"] != "real" {
		t.Fatalf("GET real autopilot journal failed: %d %s", jrReal.status, jrReal.body)
	}
	auReal := h.do("GET", "/v1/trading/autopilot/audit?engineType=hermes", nil, bearer(access))
	if auReal.status != 200 || auReal.json(t)["mode"] != "real" || auReal.json(t)["engineType"] != "hermes" {
		t.Fatalf("GET real autopilot audit failed: %d %s", auReal.status, auReal.body)
	}

	expReq, _ := http.NewRequest(http.MethodGet, h.srv.URL+"/v1/trading/autopilot/audit/export?format=csv&scope=cycles&engineType=hermes", nil)
	expReq.Header.Set("Authorization", "Bearer "+access)
	expRes, err := http.DefaultClient.Do(expReq)
	if err != nil {
		t.Fatalf("GET audit export failed: %v", err)
	}
	defer func() { _ = expRes.Body.Close() }()
	if expRes.StatusCode != 200 {
		t.Fatalf("GET audit export status=%d", expRes.StatusCode)
	}
	if expRes.Header.Get("Cache-Control") != "no-store" {
		t.Fatalf("expected Cache-Control: no-store, got %q", expRes.Header.Get("Cache-Control"))
	}
	if !strings.Contains(expRes.Header.Get("Content-Type"), "text/csv") {
		t.Fatalf("expected text/csv Content-Type, got %q", expRes.Header.Get("Content-Type"))
	}
	if !strings.Contains(expRes.Header.Get("Content-Disposition"), "nyxholm-trading-audit-cycles.csv") {
		t.Fatalf("expected attachment Content-Disposition, got %q", expRes.Header.Get("Content-Disposition"))
	}
	var csvBuf bytes.Buffer
	_, _ = csvBuf.ReadFrom(expRes.Body)
	if !strings.Contains(csvBuf.String(), "c1,hermes,cycles") {
		t.Fatalf("unexpected exported CSV body: %q", csvBuf.String())
	}
}
