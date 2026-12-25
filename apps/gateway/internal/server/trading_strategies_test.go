package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
)

func TestTradingStrategiesHandler(t *testing.T) {
	type seen struct{ method, path, query, body string }
	var mu sync.Mutex
	var calls []seen
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		mu.Lock()
		calls = append(calls, seen{r.Method, r.URL.Path, r.URL.RawQuery, string(raw)})
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/v1/trading/strategies":
			_ = json.NewEncoder(w).Encode(map[string]any{"general": map[string]any{"version": 1}, "profiles": map[string]any{}, "proposals": []any{}})
		case r.Method == http.MethodPut && r.URL.Path == "/v1/trading/strategies/general":
			w.Header().Set("Content-Type", "application/problem+json")
			w.WriteHeader(http.StatusConflict)
			_ = json.NewEncoder(w).Encode(map[string]any{"type": "about:blank", "title": "Versi berubah", "status": 409, "code": "strategy_version_conflict"})
		case r.Method == http.MethodPost && r.URL.Path == "/v1/trading/strategies/proposals":
			w.WriteHeader(http.StatusCreated)
			_ = json.NewEncoder(w).Encode(map[string]any{"id": "p1", "status": "pending"})
		case r.Method == http.MethodGet && r.URL.Path == "/v1/trading/strategies/preview":
			_ = json.NewEncoder(w).Encode(map[string]any{"compiledPrompt": "x", "profileKey": "zero"})
		case r.Method == http.MethodPost && r.URL.Path == "/v1/trading/strategies/proposals/p1/accept":
			_ = json.NewEncoder(w).Encode(map[string]any{"proposal": map[string]any{"id": "p1", "status": "accepted"}, "document": nil})
		default:
			http.NotFound(w, r)
		}
	}))
	defer engine.Close()

	h := newTradingHarness(t, engine.URL)
	if r := h.do("GET", "/v1/trading/strategies", nil, nil); r.status != http.StatusUnauthorized {
		t.Fatalf("unauthenticated: got %d, want 401", r.status)
	}
	_, access := h.onboard()
	auth := bearer(access)

	res := h.do("GET", "/v1/trading/strategies", nil, auth)
	if res.status != http.StatusOK || res.header.Get("Cache-Control") != "no-store" {
		t.Fatalf("GET root: %d %s", res.status, res.body)
	}
	if _, ok := res.json(t)["general"]; !ok {
		t.Fatalf("GET root body: %s", res.body)
	}

	res = h.do("GET", "/v1/trading/strategies/preview?profileKey=zero&instrument=XAUUSDm&junk=1", nil, auth)
	if res.status != http.StatusOK {
		t.Fatalf("preview: %d %s", res.status, res.body)
	}
	if last := calls[len(calls)-1]; last.query != "instrument=XAUUSDm&profileKey=zero" {
		t.Fatalf("preview query not sanitized: %q", last.query)
	}
	if r := h.do("GET", "/v1/trading/strategies/preview?profileKey=vip", nil, auth); r.status != http.StatusBadRequest {
		t.Fatalf("bad profileKey: got %d", r.status)
	}

	res = h.do("PUT", "/v1/trading/strategies/general", map[string]any{"markdown": "# x", "expectedVersion": 1}, auth)
	if res.status != http.StatusConflict {
		t.Fatalf("PUT general conflict: got %d %s", res.status, res.body)
	}

	res = h.do("POST", "/v1/trading/strategies/proposals", map[string]any{"scope": "general", "markdown": "# y"}, auth)
	if res.status != http.StatusCreated || res.json(t)["id"] != "p1" {
		t.Fatalf("POST proposal: %d %s", res.status, res.body)
	}

	res = h.do("POST", "/v1/trading/strategies/proposals/p1/accept", nil, auth)
	if res.status != http.StatusOK {
		t.Fatalf("accept: %d %s", res.status, res.body)
	}

	if r := h.do("PUT", "/v1/trading/strategies/profiles/vip", map[string]any{"markdown": "x"}, auth); r.status != http.StatusNotFound {
		t.Fatalf("unknown profile: got %d", r.status)
	}
	if r := h.do("DELETE", "/v1/trading/strategies/general", nil, auth); r.status != http.StatusMethodNotAllowed || r.header.Get("Allow") != "PUT" {
		t.Fatalf("DELETE general: got %d allow=%q", r.status, r.header.Get("Allow"))
	}
	if r := h.do("GET", "/v1/trading/strategies/proposals/../../x", nil, auth); r.status == http.StatusOK {
		t.Fatalf("traversal path must not proxy")
	}

	hNo := newHarness(t, true)
	_, accessNo := hNo.onboard()
	if r := hNo.do("GET", "/v1/trading/strategies", nil, bearer(accessNo)); r.status != http.StatusServiceUnavailable {
		t.Fatalf("unconfigured: got %d", r.status)
	}
}
