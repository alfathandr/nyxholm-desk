package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
)

func TestPythonBotRoute(t *testing.T) {
	cases := []struct {
		rest, method, path, action string
		ok                         bool
	}{
		{"", "GET", "/v1/trading/python-bots", "", true},
		{"coordination", "GET", "/v1/trading/python-bots/coordination", "", true},
		{"coordination/history", "GET", "/v1/trading/python-bots/coordination/history", "", true},
		{"coordination/rollback", "POST", "/v1/trading/python-bots/coordination/rollback", "trading.pybots.coordination.rollback", true},
		{"reset-daily-state-all", "POST", "/v1/trading/python-bots/reset-daily-state-all", "trading.pybots.reset_daily_state_all", true},
		{"capabilities", "GET", "/v1/trading/python-bots/capabilities", "", true},
		{"config/batch", "POST", "/v1/trading/python-bots/config/batch", "trading.pybots.config.batch", true},
		{"mm_hunter/config/schema", "GET", "/v1/trading/python-bots/mm_hunter/config/schema", "", true},
		{"mm_hunter/config/validate", "PUT", "/v1/trading/python-bots/mm_hunter/config/validate", "", true},
		{"pause-all", "POST", "/v1/trading/python-bots/pause-all", "trading.pybots.pause_all", true},
		{"audit", "GET", "/v1/trading/python-bots/audit", "", true},
		{"telemetry", "GET", "/v1/trading/python-bots/telemetry", "", true},
		{"chart-activity", "GET", "/v1/trading/python-bots/chart-activity", "", true},
		{"mm_hunter", "GET", "/v1/trading/python-bots/mm_hunter", "", true},
		{"trend_runner/config", "PUT", "/v1/trading/python-bots/trend_runner/config", "trading.pybots.config.update", true},
		{"hyper_scalper/config/history", "GET", "/v1/trading/python-bots/hyper_scalper/config/history", "", true},
		{"mm_hunter/config/rollback", "POST", "/v1/trading/python-bots/mm_hunter/config/rollback", "trading.pybots.config.rollback", true},
		{"mm_hunter/start", "POST", "/v1/trading/python-bots/mm_hunter/start", "trading.pybots.start", true},
		{"mm_hunter/reset-cooldown", "POST", "/v1/trading/python-bots/mm_hunter/reset-cooldown", "trading.pybots.reset_cooldown", true},
		{"mm_hunter/reset-daily-state", "POST", "/v1/trading/python-bots/mm_hunter/reset-daily-state", "trading.pybots.reset_daily_state", true},
		{"mm_hunter/close-positions", "POST", "/v1/trading/python-bots/mm_hunter/close-positions", "trading.pybots.close_positions", true},
		{"mm_hunter/run-once", "POST", "/v1/trading/python-bots/mm_hunter/run-once", "trading.pybots.run_once", true},
		{"ai_autopilot", "", "", "", false},
		{"manual/start", "", "", "", false},
		{"mm_hunter/nope", "", "", "", false},
		{"mm_hunter/config/other", "", "", "", false},
		{"mm_hunter/start/extra", "", "", "", false},
		{"mm_hunter/../x", "", "", "", false},
		{"audit/x", "", "", "", false},
	}
	for _, c := range cases {
		m, p, a, ok := pythonBotRoute(c.rest)
		if ok != c.ok || m != c.method || p != c.path || a != c.action {
			t.Errorf("%q: got (%s %s %s %v), want (%s %s %s %v)", c.rest, m, p, a, ok, c.method, c.path, c.action, c.ok)
		}
	}
}

func TestTradingPythonBotsHandler(t *testing.T) {
	type seen struct{ method, path, query, body string }
	var mu sync.Mutex
	var calls []seen
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		mu.Lock()
		calls = append(calls, seen{r.Method, r.URL.Path, r.URL.RawQuery, string(raw)})
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		if r.Method == http.MethodPut && r.URL.Path == "/v1/trading/python-bots/mm_hunter/config" {
			w.Header().Set("Content-Type", "application/problem+json")
			w.WriteHeader(http.StatusUnprocessableEntity)
			_ = json.NewEncoder(w).Encode(map[string]any{"title": "bad", "detail": "risk.maxDailyLossUsd too high", "status": 422, "code": "invalid_config"})
			return
		}
		if r.Method == http.MethodPut && r.URL.Path == "/v1/trading/python-bots/coordination" && strings.Contains(string(raw), `"allow"`) {
			w.Header().Set("Content-Type", "application/problem+json")
			w.WriteHeader(http.StatusUnprocessableEntity)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"title": "Konfigurasi tidak valid", "status": 422, "code": "invalid_config",
				"detail": []string{"oppositeDirectionPolicy: Input should be one of the allowed values"},
				"errors": []map[string]any{{"path": "oppositeDirectionPolicy", "received": "allow", "allowed": []string{"block_same_symbol", "allow_independent"}}},
			})
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"ok": true})
	}))
	defer engine.Close()
	last := func() seen { mu.Lock(); defer mu.Unlock(); return calls[len(calls)-1] }

	h := newTradingHarness(t, engine.URL)
	if r := h.do("GET", "/v1/trading/python-bots", nil, nil); r.status != http.StatusUnauthorized {
		t.Fatalf("unauthenticated: got %d", r.status)
	}
	_, access := h.onboard()
	auth := bearer(access)

	tests := []struct {
		name, method, path string
		body               any
		wantStatus         int
		wantQuery          string
	}{
		{"summary", "GET", "/v1/trading/python-bots", nil, 200, ""},
		{"detail", "GET", "/v1/trading/python-bots/trend_runner", nil, 200, ""},
		{"watch chart", "GET", "/v1/trading/python-bots/watch-chart?instrument=BTCUSD&timeframe=M5&count=100&junk=1", nil, 200,
			"count=100&instrument=BTCUSD&timeframe=M5"},
		{"watch chart bad tf", "GET", "/v1/trading/python-bots/watch-chart?instrument=BTCUSD&timeframe=X9", nil, 400, ""},
		{"audit manual reset type", "GET", "/v1/trading/python-bots/audit?botId=mm_hunter&eventType=manual_daily_reset", nil, 200,
			"botId=mm_hunter&eventType=manual_daily_reset"},
		{"audit sanitized", "GET", "/v1/trading/python-bots/audit?botId=mm_hunter&instrument=XAUUSD&eventType=SIGNAL_SKIPPED&limit=50&since=2026-12-18T00:00:00Z&junk=1", nil, 200,
			"botId=mm_hunter&eventType=SIGNAL_SKIPPED&instrument=XAUUSD&limit=50&since=2026-12-18T00%3A00%3A00Z"},
		{"audit bad bot", "GET", "/v1/trading/python-bots/audit?botId=ai_autopilot", nil, 400, ""},
		{"audit bad limit", "GET", "/v1/trading/python-bots/audit?limit=99999", nil, 400, ""},
		{"telemetry", "GET", "/v1/trading/python-bots/telemetry?botId=mm_hunter&mode=shadow&window=7d", nil, 200, "botId=mm_hunter&mode=shadow&window=7d"},
		{"telemetry bad mode", "GET", "/v1/trading/python-bots/telemetry?mode=real", nil, 400, ""},
		{"telemetry bad window", "GET", "/v1/trading/python-bots/telemetry?window=1y", nil, 400, ""},
		{"chart", "GET", "/v1/trading/python-bots/chart-activity?instrument=XAUUSD&limit=200", nil, 200, "instrument=XAUUSD&limit=200"},
		{"chart bad instrument", "GET", "/v1/trading/python-bots/chart-activity?instrument=XAU%3BDROP", nil, 400, ""},
		{"history", "GET", "/v1/trading/python-bots/mm_hunter/config/history?limit=10", nil, 200, "limit=10"},
		{"start", "POST", "/v1/trading/python-bots/mm_hunter/start", map[string]any{"executionMode": "shadow"}, 200, ""},
		{"stop empty body", "POST", "/v1/trading/python-bots/mm_hunter/stop", nil, 200, ""},
		{"rollback", "POST", "/v1/trading/python-bots/mm_hunter/config/rollback", map[string]any{"revision": 1}, 200, ""},
		{"rollback no body", "POST", "/v1/trading/python-bots/mm_hunter/config/rollback", nil, 400, ""},
		{"config upstream 422", "PUT", "/v1/trading/python-bots/mm_hunter/config", map[string]any{"config": map[string]any{}}, 422, ""},
		{"config ok", "PUT", "/v1/trading/python-bots/trend_runner/config", map[string]any{"updatedBy": "hermes", "config": map[string]any{}}, 200, ""},
		{"coordination get", "GET", "/v1/trading/python-bots/coordination", nil, 200, ""},
		{"coordination put", "PUT", "/v1/trading/python-bots/coordination", map[string]any{"oppositeDirectionPolicy": "block_same_symbol"}, 200, ""},
		{"coordination dry run", "PUT", "/v1/trading/python-bots/coordination?dryRun=true&junk=1", map[string]any{"oppositeDirectionPolicy": "block_same_symbol"}, 200, "dryRun=true"},
		{"coordination bad dry run", "PUT", "/v1/trading/python-bots/coordination?dryRun=maybe", map[string]any{"reason": "x"}, 400, ""},
		{"coordination history", "GET", "/v1/trading/python-bots/coordination/history?limit=20", nil, 200, "limit=20"},
		{"coordination rollback", "POST", "/v1/trading/python-bots/coordination/rollback", map[string]any{"revision": 1}, 200, ""},
		{"reset daily all", "POST", "/v1/trading/python-bots/reset-daily-state-all", map[string]any{"reason": "x"}, 200, ""},
		{"capabilities", "GET", "/v1/trading/python-bots/capabilities", nil, 200, ""},
		{"config schema", "GET", "/v1/trading/python-bots/mm_hunter/config/schema", nil, 200, ""},
		{"config validate", "PUT", "/v1/trading/python-bots/mm_hunter/config/validate", map[string]any{"config": map[string]any{}}, 200, ""},
		{"config batch", "POST", "/v1/trading/python-bots/config/batch?dryRun=true", map[string]any{"items": []any{}}, 200, "dryRun=true"},
		{"detail fields", "GET", "/v1/trading/python-bots/mm_hunter?fields=activeConfig,runtimeState&includeSchema=false&junk=1", nil, 200, "fields=activeConfig%2CruntimeState&includeSchema=false"},
		{"detail bad fields", "GET", "/v1/trading/python-bots/mm_hunter?fields=a%3Bb", nil, 400, ""},
		{"pause-all", "POST", "/v1/trading/python-bots/pause-all", map[string]any{"reason": "x"}, 200, ""},
		{"trades", "GET", "/v1/trading/python-bots/trades?botId=mm_hunter&mode=live&limit=20&since=2026-12-18T00:00:00Z&junk=1", nil, 200,
			"botId=mm_hunter&limit=20&mode=live&since=2026-12-18T00%3A00%3A00Z"},
		{"trades bad bot", "GET", "/v1/trading/python-bots/trades?botId=x", nil, 400, ""},
		{"telemetry breakdown", "GET", "/v1/trading/python-bots/telemetry?breakdown=true&minSample=20&until=2026-12-19T00:00:00Z", nil, 200,
			"breakdown=true&minSample=20&until=2026-12-19T00%3A00%3A00Z"},
		{"telemetry bad min sample", "GET", "/v1/trading/python-bots/telemetry?minSample=0", nil, 400, ""},
		{"audit summary", "GET", "/v1/trading/python-bots/audit/summary?window=24h&botId=mm_hunter", nil, 200, "botId=mm_hunter&window=24h"},
		{"audit skip reason", "GET", "/v1/trading/python-bots/audit?skipReason=BLOCKED_BLACKOUT&cursor=40", nil, 200, "cursor=40&skipReason=BLOCKED_BLACKOUT"},
		{"health", "GET", "/v1/trading/python-bots/health", nil, 200, ""},
		{"quote stats", "GET", "/v1/trading/python-bots/quote-stats", nil, 200, ""},
		{"specs", "GET", "/v1/trading/python-bots/instruments/specs?instrument=XAUUSD", nil, 200, "instrument=XAUUSD"},
		{"history all", "GET", "/v1/trading/python-bots/history?limit=5", nil, 200, "limit=5"},
		{"exposure", "GET", "/v1/trading/python-bots/coordination/exposure", nil, 200, ""},
		{"pause status", "GET", "/v1/trading/python-bots/pause-status", nil, 200, ""},
		{"resume all", "POST", "/v1/trading/python-bots/resume-all", map[string]any{"confirm": true, "reason": "x"}, 200, ""},
		{"blocked signals", "GET", "/v1/trading/python-bots/blocked-signals?botId=mm_hunter&window=24h", nil, 200, "botId=mm_hunter&window=24h"},
		{"blackouts get", "GET", "/v1/trading/python-bots/blackouts", nil, 200, ""},
		{"blackouts add", "POST", "/v1/trading/python-bots/blackouts", map[string]any{"startsAt": "x"}, 200, ""},
		{"blackouts delete", "DELETE", "/v1/trading/python-bots/blackouts/3", nil, 200, ""},
		{"presets list", "GET", "/v1/trading/python-bots/presets?allVersions=true", nil, 200, "allVersions=true"},
		{"preset save", "POST", "/v1/trading/python-bots/presets", map[string]any{"name": "a"}, 200, ""},
		{"preset apply", "POST", "/v1/trading/python-bots/presets/a/apply", map[string]any{"botIds": []string{"mm_hunter"}}, 200, ""},
		{"preset delete", "DELETE", "/v1/trading/python-bots/presets/a", nil, 200, ""},
		{"mandates list", "GET", "/v1/trading/python-bots/mandates", nil, 200, ""},
		{"mandate create", "POST", "/v1/trading/python-bots/mandates", map[string]any{"botIds": []string{"mm_hunter"}}, 200, ""},
		{"mandate get", "GET", "/v1/trading/python-bots/mandates/m1", nil, 200, ""},
		{"mandate policy", "PUT", "/v1/trading/python-bots/mandates/policy", map[string]any{"requireMandateForAgent": true}, 200, ""},
		{"mandate extend", "POST", "/v1/trading/python-bots/mandates/m1/extend", map[string]any{"expiresAt": "x"}, 200, ""},
		{"mandate revoke", "POST", "/v1/trading/python-bots/mandates/m1/revoke", nil, 200, ""},
		{"mandate pause", "POST", "/v1/trading/python-bots/mandates/m1/pause", nil, 200, ""},
		{"experiments list", "GET", "/v1/trading/python-bots/mm_hunter/experiments?minSample=30", nil, 200, "minSample=30"},
		{"experiment create", "POST", "/v1/trading/python-bots/mm_hunter/experiments", map[string]any{"name": "a"}, 200, ""},
		{"experiment stop", "POST", "/v1/trading/python-bots/mm_hunter/experiments/e1/stop", nil, 200, ""},
		{"backtest", "POST", "/v1/trading/python-bots/mm_hunter/backtest", map[string]any{"candidate": map[string]any{}}, 200, ""},
		{"effective", "GET", "/v1/trading/python-bots/mm_hunter/effective-config?instrument=XAUUSD&accountProfile=cent", nil, 200, "accountProfile=cent&instrument=XAUUSD"},
		{"instrument set", "PUT", "/v1/trading/python-bots/mm_hunter/instrument?dryRun=true&junk=1", map[string]any{"instrument": "XAUUSD"}, 200, "dryRun=true"},
		{"instrument set no body", "PUT", "/v1/trading/python-bots/mm_hunter/instrument", nil, 400, ""},
		{"instrument set bad dry run", "PUT", "/v1/trading/python-bots/mm_hunter/instrument?dryRun=x", map[string]any{"instrument": "XAUUSD"}, 400, ""},
		{"instrument set wrong method", "POST", "/v1/trading/python-bots/mm_hunter/instrument", map[string]any{}, 405, ""},
		{"instrument set unknown bot", "PUT", "/v1/trading/python-bots/ai_autopilot/instrument", map[string]any{}, 404, ""},
		{"toggle", "PUT", "/v1/trading/python-bots/mm_hunter/instruments/XAUUSD?dryRun=true&junk=1", map[string]any{"enabled": true}, 200, "dryRun=true"},
		{"toggle no body", "PUT", "/v1/trading/python-bots/mm_hunter/instruments/XAUUSD", nil, 400, ""},
		{"toggle bad dry run", "PUT", "/v1/trading/python-bots/mm_hunter/instruments/XAUUSD?dryRun=x", map[string]any{"enabled": true}, 400, ""},
		{"toggle wrong method", "POST", "/v1/trading/python-bots/mm_hunter/instruments/XAUUSD", map[string]any{"enabled": true}, 405, ""},
		{"toggle get", "GET", "/v1/trading/python-bots/mm_hunter/instruments/XAUUSD", nil, 405, ""},
		{"toggle unknown bot", "PUT", "/v1/trading/python-bots/ai_autopilot/instruments/XAUUSD", map[string]any{"enabled": true}, 404, ""},
		{"toggle bad inst", "PUT", "/v1/trading/python-bots/mm_hunter/instruments/XAU%3BX", map[string]any{"enabled": true}, 404, ""},
		{"instrument settings list", "GET", "/v1/trading/python-bots/mm_hunter/instrument-settings", nil, 200, ""},
		{"instrument settings list post", "POST", "/v1/trading/python-bots/mm_hunter/instrument-settings", map[string]any{}, 405, ""},
		{"instrument settings put", "PUT", "/v1/trading/python-bots/mm_hunter/instrument-settings/XAUUSD?dryRun=true&junk=1", map[string]any{"config": map[string]any{}}, 200, "dryRun=true"},
		{"instrument settings put no body", "PUT", "/v1/trading/python-bots/mm_hunter/instrument-settings/XAUUSD", nil, 400, ""},
		{"instrument settings put bad dry run", "PUT", "/v1/trading/python-bots/mm_hunter/instrument-settings/XAUUSD?dryRun=1", map[string]any{"a": 1}, 400, ""},
		{"instrument settings delete no body", "DELETE", "/v1/trading/python-bots/mm_hunter/instrument-settings/XAUUSD", nil, 200, ""},
		{"instrument settings delete body", "DELETE", "/v1/trading/python-bots/mm_hunter/instrument-settings/XAUUSD", map[string]any{"reason": "x"}, 200, ""},
		{"instrument settings post", "POST", "/v1/trading/python-bots/mm_hunter/instrument-settings/XAUUSD", map[string]any{}, 405, ""},
		{"instrument settings get one", "GET", "/v1/trading/python-bots/mm_hunter/instrument-settings/XAUUSD", nil, 405, ""},
		{"instrument settings bad inst", "PUT", "/v1/trading/python-bots/mm_hunter/instrument-settings/XAU%3BX", map[string]any{"a": 1}, 404, ""},
		{"live multi get", "GET", "/v1/trading/python-bots/live-multi-instrument", nil, 200, ""},
		{"live multi put", "PUT", "/v1/trading/python-bots/live-multi-instrument", map[string]any{"enabled": false, "reason": "x"}, 200, ""},
		{"live multi post", "POST", "/v1/trading/python-bots/live-multi-instrument", nil, 405, ""},
		{"unknown x", "GET", "/v1/trading/python-bots/mandates/m1/nope", nil, 404, ""},
		{"x wrong method", "POST", "/v1/trading/python-bots/health", nil, 405, ""},
		{"unknown bot", "POST", "/v1/trading/python-bots/ai_autopilot/stop", nil, 404, ""},
		{"wrong method", "DELETE", "/v1/trading/python-bots/mm_hunter/start", nil, 405, ""},
		{"wrong method read", "POST", "/v1/trading/python-bots/audit", nil, 405, ""},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			res := h.do(tc.method, tc.path, tc.body, auth)
			if res.status != tc.wantStatus {
				t.Fatalf("got %d, want %d: %s", res.status, tc.wantStatus, res.body)
			}
			if tc.wantQuery != "" && last().query != tc.wantQuery {
				t.Fatalf("query %q, want %q", last().query, tc.wantQuery)
			}
		})
	}

	// A structured 422 (errors with path/received/allowed) reaches the client intact.
	res := h.do("PUT", "/v1/trading/python-bots/coordination", map[string]any{"oppositeDirectionPolicy": "allow"}, auth)
	if res.status != http.StatusUnprocessableEntity ||
		!strings.Contains(string(res.body), `"allowed":["block_same_symbol","allow_independent"]`) ||
		!strings.Contains(string(res.body), `"received":"allow"`) {
		t.Fatalf("structured 422 lost: %d %s", res.status, res.body)
	}

	// Raw invalid JSON is rejected before reaching the engine.
	mu.Lock()
	n := len(calls)
	mu.Unlock()
	if res := h.do("POST", "/v1/trading/python-bots/mm_hunter/start", []byte("{not json"), auth); res.status != http.StatusBadRequest {
		t.Fatalf("invalid json: got %d", res.status)
	}
	mu.Lock()
	if len(calls) != n {
		t.Fatalf("invalid JSON reached engine")
	}
	mu.Unlock()

	hNo := newHarness(t, true)
	_, accessNo := hNo.onboard()
	if r := hNo.do("GET", "/v1/trading/python-bots", nil, bearer(accessNo)); r.status != http.StatusServiceUnavailable {
		t.Fatalf("unconfigured: got %d", r.status)
	}
}

func TestFormatPythonBotsLine(t *testing.T) {
	raw := json.RawMessage(`{"items":[
	 {"botId":"mm_hunter","status":"OFF","executionMode":"shadow","openPositionsCount":0,"todayRealizedPnlUsd":0,"todayFloatingPnlUsd":0,"configRevision":1},
	 {"botId":"hyper_scalper","status":"SCANNING","executionMode":"demo_sim","openPositionsCount":1,"todayRealizedPnlUsd":1.0,"todayFloatingPnlUsd":0.42,"configRevision":2},
	 {"botId":"trend_runner","status":"PAUSED","executionMode":"demo_sim","openPositionsCount":0,"todayRealizedPnlUsd":-2.5,"todayFloatingPnlUsd":0,"configRevision":1}]}`)
	want := "Python Bots: mm_hunter[OFF/shadow pos=0 pnl=$0.00 rev=1], hyper_scalper[SCANNING/demo_sim pos=1 pnl=+$1.42 rev=2], trend_runner[PAUSED/demo_sim pos=0 pnl=-$2.50 rev=1]\n"
	if got := formatPythonBotsLine(raw); got != want {
		t.Fatalf("got %q\nwant %q", got, want)
	}
	for _, bad := range []string{``, `null`, `{}`, `{"items":[]}`, `not json`} {
		if got := formatPythonBotsLine(json.RawMessage(bad)); got != "" {
			t.Errorf("%q: expected empty, got %q", bad, got)
		}
	}
}

func TestPythonBotAgentMarking(t *testing.T) {
	got := pythonBotMarkAgent(json.RawMessage(`{"a":1,"viaAgent":false}`), true)
	if !strings.Contains(string(got), `"viaAgent":true`) {
		t.Fatalf("hermes call must carry viaAgent=true: %s", got)
	}
	got = pythonBotMarkAgent(json.RawMessage(`{"a":1,"viaAgent":true,"mandateId":"m"}`), false)
	if strings.Contains(string(got), "viaAgent") || !strings.Contains(string(got), `"mandateId":"m"`) {
		t.Fatalf("owner call must not carry a spoofed viaAgent: %s", got)
	}
	if string(pythonBotMarkAgent(json.RawMessage(`[1]`), true)) != `[1]` {
		t.Fatal("non-object body must pass through")
	}
	for path, want := range map[string]bool{
		pythonBotsBase + "/mm_hunter/config":          true,
		pythonBotsBase + "/config/batch":              true,
		pythonBotsBase + "/presets/a/apply":           true,
		pythonBotsBase + "/coordination":              true,
		pythonBotsBase + "/live-multi-instrument":     true,
		pythonBotsBase + "/mm_hunter/start":           false,
		pythonBotsBase + "/blackouts":                 false,
		pythonBotsBase + "/coordination/rollback":     true,
		pythonBotsBase + "/mm_hunter/config/rollback": true,
	} {
		method := http.MethodPost
		if strings.HasSuffix(path, "/config") || path == pythonBotsBase+"/coordination" || strings.HasSuffix(path, "/live-multi-instrument") {
			method = http.MethodPut
		}
		if pythonBotAgentBody(path, method) != want {
			t.Errorf("%s %s: want %v", method, path, want)
		}
	}
}

func TestPythonBotInstrumentRoutes(t *testing.T) {
	for rest, want := range map[string]string{
		"mm_hunter/instrument":                     "/v1/trading/python-bots/mm_hunter/instrument",
		"trend_runner/instrument-settings":         "/v1/trading/python-bots/trend_runner/instrument-settings",
		"hyper_scalper/instrument-settings/BTCUSD": "/v1/trading/python-bots/hyper_scalper/instrument-settings/BTCUSD",
	} {
		x, ok := pythonBotRouteX(rest)
		if !ok || x.enginePath != want || x.ownerOnly {
			t.Errorf("%q: got %+v ok=%v", rest, x, ok)
		}
	}
	if _, ok := pythonBotRouteX("mm_hunter/instrument-settings/.."); ok {
		t.Error("dot-only instrument must not route")
	}
	if x, ok := pythonBotRouteX("mm_hunter/instruments/XAUUSD"); !ok || x.action != "trading.pybots.instrument.toggle" || x.ownerOnly {
		t.Errorf("toggle route: %+v ok=%v", x, ok)
	}
	if x, ok := pythonBotRouteX("trend_runner/health"); !ok || x.ownerOnly ||
		x.enginePath != pythonBotsBase+"/trend_runner/health" {
		t.Errorf("bot health route: %+v ok=%v", x, ok)
	}
	if x, ok := pythonBotRouteX("mm_hunter/release-unknown-orders"); !ok || !x.ownerOnly || !x.bodyRequired ||
		x.enginePath != pythonBotsBase+"/mm_hunter/release-unknown-orders" {
		t.Errorf("release route: %+v ok=%v", x, ok)
	}
	if x, _ := pythonBotRouteX("mm_hunter/instrument"); x.action != "trading.pybots.instrument.set" {
		t.Errorf("action %q", x.action)
	}
	for path, method := range map[string]string{
		pythonBotsBase + "/mm_hunter/instrument":                 http.MethodPut,
		pythonBotsBase + "/mm_hunter/instrument-settings/XAUUSD": http.MethodPut,
	} {
		if !pythonBotAgentBody(path, method) {
			t.Errorf("%s %s: want agent body", method, path)
		}
	}
	if !pythonBotAgentBody(pythonBotsBase+"/mm_hunter/instrument-settings/XAUUSD", http.MethodDelete) {
		t.Error("DELETE must carry agent flag when a body exists")
	}
}

func TestPythonBotInstrumentAgentInjection(t *testing.T) {
	var seenMethod, seenPath, seenBody string
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		seenMethod, seenPath, seenBody = r.Method, r.URL.Path, string(raw)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"ok": true})
	}))
	defer engine.Close()
	h := newTradingHarness(t, engine.URL)
	_, access := h.onboard()
	hermes := bearer(access)
	hermes["X-Nyx-Via"] = "hermes"
	owner := bearer(access)
	base := "/v1/trading/python-bots/mm_hunter"

	for _, c := range []struct{ method, path string }{
		{"PUT", base + "/instrument"},
		{"PUT", base + "/instruments/XAUUSD"},
		{"PUT", base + "/instrument-settings/XAUUSD"},
		{"DELETE", base + "/instrument-settings/XAUUSD"},
	} {
		if r := h.do(c.method, c.path, map[string]any{"instrument": "XAUUSD", "viaAgent": false}, hermes); r.status != 200 || !strings.Contains(seenBody, `"viaAgent":true`) || seenMethod != c.method {
			t.Errorf("hermes %s %s: %d %s", c.method, c.path, r.status, seenBody)
		}
		if r := h.do(c.method, c.path, map[string]any{"instrument": "XAUUSD", "viaAgent": true}, owner); r.status != 200 || strings.Contains(seenBody, "viaAgent") {
			t.Errorf("owner %s %s must strip viaAgent: %d %s", c.method, c.path, r.status, seenBody)
		}
	}
	// DELETE without body reaches the engine without a body and without failing.
	for _, hdr := range []map[string]string{hermes, owner} {
		if r := h.do("DELETE", base+"/instrument-settings/XAUUSD", nil, hdr); r.status != 200 || seenBody != "" || seenPath != "/v1/trading/python-bots/mm_hunter/instrument-settings/XAUUSD" {
			t.Errorf("delete no body: %d path=%q body=%q", r.status, seenPath, seenBody)
		}
	}
}

func TestPythonBotMandateOwnerOnly(t *testing.T) {
	var seenBody string
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		seenBody = string(raw)
		w.Header().Set("Content-Type", "application/json")
		if strings.Contains(r.URL.Path, "/mandates") && r.Method == http.MethodGet && strings.HasSuffix(r.URL.Path, "/deny") {
			w.WriteHeader(http.StatusForbidden)
			_ = json.NewEncoder(w).Encode(map[string]any{"title": "x", "status": 403, "code": "mandate_violation"})
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"ok": true})
	}))
	defer engine.Close()
	h := newTradingHarness(t, engine.URL)
	_, access := h.onboard()
	hdr := bearer(access)
	hdr["X-Nyx-Via"] = "hermes"

	for _, c := range []struct {
		method, path string
		want         int
	}{
		{"POST", "/v1/trading/python-bots/mandates", 403},
		{"PUT", "/v1/trading/python-bots/mandates/policy", 403},
		{"POST", "/v1/trading/python-bots/mandates/m1/extend", 403},
		{"POST", "/v1/trading/python-bots/mandates/m1/resume", 403},
		{"POST", "/v1/trading/python-bots/mandates/m1/revoke", 403},
		{"GET", "/v1/trading/python-bots/mandates", 200},
		{"POST", "/v1/trading/python-bots/mandates/m1/pause", 200},
		{"POST", "/v1/trading/python-bots/mandates/pause-all", 200},
	} {
		var body any
		if c.method != "GET" && !strings.HasSuffix(c.path, "pause") && !strings.HasSuffix(c.path, "pause-all") {
			body = map[string]any{"x": 1}
		}
		if r := h.do(c.method, c.path, body, hdr); r.status != c.want {
			t.Errorf("hermes %s %s: got %d want %d: %s", c.method, c.path, r.status, c.want, r.body)
		}
	}

	// Agent config writes get viaAgent injected; owner writes get it stripped.
	if r := h.do("PUT", "/v1/trading/python-bots/mm_hunter/config", map[string]any{"config": map[string]any{}}, hdr); r.status != 200 || !strings.Contains(seenBody, `"viaAgent":true`) {
		t.Fatalf("agent write: %d %s", r.status, seenBody)
	}
	if r := h.do("PUT", "/v1/trading/python-bots/mm_hunter/config", map[string]any{"config": map[string]any{}, "viaAgent": true}, bearer(access)); r.status != 200 || strings.Contains(seenBody, "viaAgent") {
		t.Fatalf("owner write: %d %s", r.status, seenBody)
	}
	// Owner can create a mandate.
	if r := h.do("POST", "/v1/trading/python-bots/mandates", map[string]any{"botIds": []string{"mm_hunter"}}, bearer(access)); r.status != 200 {
		t.Fatalf("owner mandate create: %d %s", r.status, r.body)
	}
}

// Setting bodies are optional field by field: an empty or sparse body reaches the engine as sent
// (no zero values injected), so the engine decides the defaults.
func TestTradingSparseSettingBodies(t *testing.T) {
	var seen []string
	var mu sync.Mutex
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		mu.Lock()
		seen = append(seen, r.Method+" "+r.URL.Path+" "+string(raw))
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"ok": true})
	}))
	defer engine.Close()
	h := newTradingHarness(t, engine.URL)
	_, access := h.onboard()
	for _, c := range []struct{ path, body, want string }{
		{"/v1/trading/risk-limits", `{}`, "PUT /v1/trading/risk-limits {}"},
		{"/v1/trading/risk-limits", `{"maxOpenPositions":3}`, `PUT /v1/trading/risk-limits {"maxOpenPositions":3}`},
		{"/v1/trading/demo/profile", `{}`, "PUT /v1/trading/demo/profile {}"},
		{"/v1/trading/demo/profile", `{"leverage":500}`, `PUT /v1/trading/demo/profile {"leverage":500}`},
	} {
		mu.Lock()
		seen = nil
		mu.Unlock()
		r := h.do("PUT", c.path, json.RawMessage(c.body), bearer(access))
		mu.Lock()
		got := ""
		if len(seen) > 0 {
			got = seen[len(seen)-1]
		}
		mu.Unlock()
		if r.status != 200 || got != c.want {
			t.Errorf("%s %s: status %d forwarded %q want %q (%s)", c.path, c.body, r.status, got, c.want, r.body)
		}
	}
}

func TestPythonBotDefaultReason(t *testing.T) {
	for in, want := range map[string]string{
		`{"confirm":true}`:            `{"confirm":true,"reason":"released from desk"}`,
		`{"reason":"checked broker"}`: `{"reason":"checked broker"}`,
		`[]`:                          `[]`,
	} {
		if got := string(pythonBotDefaultReason([]byte(in))); got != want {
			t.Errorf("%s: got %s want %s", in, got, want)
		}
	}
}

func TestPythonBotAiAutopilotRoute(t *testing.T) {
	var seen, seenBody string
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		seen, seenBody = r.Method+" "+r.URL.RequestURI(), string(raw)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"ok": true})
	}))
	defer engine.Close()
	h := newTradingHarness(t, engine.URL)
	_, access := h.onboard()
	owner, agent := bearer(access), bearer(access)
	agent["X-Nyx-Via"] = "hermes"
	const base = "/v1/trading/python-bots"
	body := map[string]any{"enabled": true, "viaAgent": true}
	for _, c := range []struct {
		method, path string
		body         any
		hdr          map[string]string
		want         int
		wantSeen     string
	}{
		{"PUT", "/mm_hunter/ai-autopilot", body, owner, 200, "PUT " + base + "/mm_hunter/ai-autopilot"},
		{"PUT", "/mm_hunter/ai-autopilot", body, agent, 403, ""},
		{"PUT", "/mm_hunter/ai-autopilot", nil, owner, 400, ""},
		{"POST", "/mm_hunter/ai-autopilot", body, owner, 405, ""},
		{"GET", "/guardian/master", nil, owner, 404, ""},
		{"PUT", "/mm_hunter/guardian/mode", body, owner, 404, ""},
	} {
		seen, seenBody = "", ""
		r := h.do(c.method, base+c.path, c.body, c.hdr)
		if r.status != c.want || seen != c.wantSeen || strings.Contains(seenBody, "viaAgent") {
			t.Errorf("%s %s: got %d seen=%q body=%q want %d %q", c.method, c.path, r.status, seen, seenBody, c.want, c.wantSeen)
		}
	}
}
