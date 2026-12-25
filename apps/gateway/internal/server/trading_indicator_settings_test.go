package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestTradingIndicatorSettingsHandler(t *testing.T) {
	var putBody, putQuery, getPath string
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/trading/indicator-settings" {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		if r.Method == http.MethodPut {
			raw, _ := io.ReadAll(r.Body)
			putBody, putQuery = string(raw), r.URL.RawQuery
			_, _ = w.Write([]byte(`{"settings":{"sweepFilter":"all"},"revision":2,"updatedAt":"now"}`))
			return
		}
		getPath = r.URL.Path
		_, _ = w.Write([]byte(`{"settings":{"sweepFilter":"trend_aligned"},"revision":0,"updatedAt":""}`))
	}))
	defer engine.Close()

	h := newTradingHarness(t, engine.URL)
	if r := h.do("GET", "/v1/trading/indicator-settings", nil, nil); r.status != http.StatusUnauthorized {
		t.Fatalf("unauthenticated GET: got %d, want 401 (%s)", r.status, r.body)
	}
	_, access := h.onboard()

	get := h.do("GET", "/v1/trading/indicator-settings", nil, bearer(access))
	if get.status != http.StatusOK || getPath != "/v1/trading/indicator-settings" {
		t.Fatalf("GET: got %d %s (upstream path %q)", get.status, get.body, getPath)
	}
	if got := get.header.Get("Cache-Control"); got != "no-store" {
		t.Fatalf("Cache-Control: got %q, want no-store", got)
	}

	put := h.do("PUT", "/v1/trading/indicator-settings?expectedRevision=1", map[string]any{"sweepFilter": "all"}, bearer(access))
	if put.status != http.StatusOK {
		t.Fatalf("PUT: got %d %s", put.status, put.body)
	}
	var echoed map[string]any
	if err := json.Unmarshal([]byte(putBody), &echoed); err != nil || echoed["sweepFilter"] != "all" {
		t.Fatalf("upstream PUT body: %q (%v)", putBody, err)
	}
	if putQuery != "expectedRevision=1" {
		t.Fatalf("upstream PUT query: got %q", putQuery)
	}

	if r := h.do("POST", "/v1/trading/indicator-settings", map[string]any{}, bearer(access)); r.status != http.StatusMethodNotAllowed {
		t.Fatalf("POST: got %d, want 405", r.status)
	}
}
