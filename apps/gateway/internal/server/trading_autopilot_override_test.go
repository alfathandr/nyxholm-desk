package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"sync"
	"testing"
)

func TestTradingAutopilotOverrideProxy(t *testing.T) {
	var mu sync.Mutex
	var calls []string
	var bodies []string
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/healthz" {
			_, _ = w.Write([]byte(`{"status":"ok"}`))
			return
		}
		if r.URL.Path == "/v1/trading/quote" {
			// Poll kurs latar belakang gateway, bukan bagian dari alur yang diuji.
			http.NotFound(w, r)
			return
		}
		raw, _ := io.ReadAll(r.Body)
		mu.Lock()
		calls = append(calls, r.Method+" "+r.URL.Path)
		bodies = append(bodies, string(raw))
		mu.Unlock()
		_ = json.NewEncoder(w).Encode(map[string]any{"running": true, "recentLogs": []any{}})
	}))
	defer engine.Close()

	h := newTradingHarness(t, engine.URL)
	_, access := h.onboard()

	if res := h.do("POST", "/v1/trading/autopilot/reevaluate-now", nil, bearer(access)); res.status != 200 {
		t.Fatalf("reevaluate-now: %d %s", res.status, res.body)
	}
	if res := h.do("POST", "/v1/trading/autopilot/override", map[string]any{"action": "skip_cooldown"}, bearer(access)); res.status != 200 {
		t.Fatalf("override skip_cooldown: %d %s", res.status, res.body)
	}

	mu.Lock()
	before := len(calls)
	mu.Unlock()
	if res := h.do("POST", "/v1/trading/autopilot/override", map[string]any{"action": "wipe_everything"}, bearer(access)); res.status != 400 {
		t.Fatalf("unknown action must be 400, got %d %s", res.status, res.body)
	}
	if res := h.do("GET", "/v1/trading/autopilot/override", nil, bearer(access)); res.status == 200 {
		t.Fatalf("GET override must not succeed")
	}
	if res := h.do("POST", "/v1/trading/autopilot/override", map[string]any{"action": "skip_cooldown"}, nil); res.status != 401 {
		t.Fatalf("override without session must be 401, got %d", res.status)
	}

	mu.Lock()
	defer mu.Unlock()
	if len(calls) != before {
		t.Fatalf("rejected requests must not reach the engine: %v", calls[before:])
	}
	found := false
	for i, c := range calls {
		if c == "POST /v1/trading/autopilot/override" && bodies[i] == `{"action":"skip_cooldown"}` {
			found = true
		}
	}
	if !found {
		t.Fatalf("override body not forwarded as expected: %v %v", calls, bodies)
	}
}

func TestBuildAutopilotAuditQueryOrigin(t *testing.T) {
	for _, o := range []string{"all", "ai", "manual"} {
		for _, exp := range []bool{false, true} {
			if got := buildAutopilotAuditQuery(url.Values{"origin": {o}}, exp).Get("origin"); got != o {
				t.Fatalf("origin %q export=%v got %q", o, exp, got)
			}
		}
	}
	if got := buildAutopilotAuditQuery(url.Values{"origin": {"hacker"}}, false); got.Has("origin") {
		t.Fatalf("invalid origin forwarded: %v", got)
	}
}

func TestTradingAutopilotHaltResetProxy(t *testing.T) {
	var mu sync.Mutex
	var calls []string
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/healthz":
			_, _ = w.Write([]byte(`{"status":"ok"}`))
			return
		case "/v1/trading/quote":
			http.NotFound(w, r)
			return
		}
		mu.Lock()
		calls = append(calls, r.Method+" "+r.URL.Path)
		mu.Unlock()
		_ = json.NewEncoder(w).Encode(map[string]any{"running": false, "recentLogs": []any{}})
	}))
	defer engine.Close()

	h := newTradingHarness(t, engine.URL)
	_, access := h.onboard()

	if res := h.do("POST", "/v1/trading/autopilot/halt-reset", nil, nil); res.status != 401 {
		t.Fatalf("halt-reset without session must be 401, got %d", res.status)
	}
	if res := h.do("GET", "/v1/trading/autopilot/halt-reset", nil, bearer(access)); res.status == 200 {
		t.Fatalf("GET halt-reset must not succeed")
	}
	if res := h.do("POST", "/v1/trading/autopilot/halt-reset", nil, bearer(access)); res.status != 200 {
		t.Fatalf("halt-reset: %d %s", res.status, res.body)
	}
	mu.Lock()
	defer mu.Unlock()
	found := false
	for _, c := range calls {
		if c == "POST /v1/trading/autopilot/halt-reset" {
			found = true
		}
	}
	if !found {
		t.Fatalf("engine was not called: %v", calls)
	}
}
