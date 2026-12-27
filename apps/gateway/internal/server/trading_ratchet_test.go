package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestTradingRatchetPermissionPassthrough(t *testing.T) {
	var seenURI, seenBody string
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/trading/quote" { // background FX broker quote, not part of this flow
			http.NotFound(w, r)
			return
		}
		seenURI = r.URL.RequestURI()
		if b, err := io.ReadAll(r.Body); err == nil {
			seenBody = string(b)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))
	defer engine.Close()

	h := newTradingHarness(t, engine.URL)
	if r := h.do("POST", "/v1/trading/positions/p1/ratchet-permission", map[string]any{"allowed": true}, nil); r.status != http.StatusUnauthorized {
		t.Fatalf("unauthenticated permission: got %d, want 401", r.status)
	}
	access := h.onboard()

	perm := h.do("POST", "/v1/trading/positions/pos-1/ratchet-permission", map[string]any{"allowed": true}, bearer(access))
	if perm.status != http.StatusOK {
		t.Fatalf("permission: got %d %s", perm.status, perm.body)
	}
	if seenURI != "/v1/trading/positions/pos-1/ratchet-permission" || !strings.Contains(seenBody, `"allowed":true`) {
		t.Fatalf("unexpected upstream permission: %q %q", seenURI, seenBody)
	}
	if empty := h.do("POST", "/v1/trading/positions/pos-1/ratchet-permission", nil, bearer(access)); empty.status != http.StatusBadRequest {
		t.Fatalf("empty permission body: got %d, want 400", empty.status)
	}

	h.do("GET", "/v1/trading/performance/summary?origin=ai&seasonId=2", nil, bearer(access))
	if seenURI != "/v1/trading/performance/summary?origin=ai" {
		t.Fatalf("performance forward: %q", seenURI)
	}
}
