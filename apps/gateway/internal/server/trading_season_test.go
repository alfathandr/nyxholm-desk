package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestTradingSeasonAndRatchetPermissionPassthrough(t *testing.T) {
	var seenMethod, seenURI, seenBody string
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/trading/quote" { // background FX broker quote, not part of this flow
			http.NotFound(w, r)
			return
		}
		seenMethod, seenURI = r.Method, r.URL.RequestURI()
		if b, err := io.ReadAll(r.Body); err == nil {
			seenBody = string(b)
		}
		if strings.HasSuffix(r.URL.Path, "/download") {
			w.Header().Set("Content-Type", "text/csv; charset=utf-8")
			w.Header().Set("Content-Disposition", `attachment; filename="season.csv"`)
			_, _ = w.Write([]byte("id,lesson\n1,x\n"))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))
	defer engine.Close()

	h := newTradingHarness(t, engine.URL)
	if r := h.do("POST", "/v1/trading/season/reset", map[string]any{}, nil); r.status != http.StatusUnauthorized {
		t.Fatalf("unauthenticated reset: got %d, want 401", r.status)
	}
	if r := h.do("POST", "/v1/trading/positions/p1/ratchet-permission", map[string]any{"allowed": true}, nil); r.status != http.StatusUnauthorized {
		t.Fatalf("unauthenticated permission: got %d, want 401", r.status)
	}
	_, access := h.onboard()

	reset := h.do("POST", "/v1/trading/season/reset", map[string]any{"clearLocalTxCache": true, "note": "uji"}, bearer(access))
	if reset.status != http.StatusOK {
		t.Fatalf("reset: got %d %s", reset.status, reset.body)
	}
	if seenMethod != http.MethodPost || seenURI != "/v1/trading/season/reset" || !strings.Contains(seenBody, `"clearLocalTxCache":true`) {
		t.Fatalf("unexpected upstream reset: %s %s %q", seenMethod, seenURI, seenBody)
	}

	if list := h.do("GET", "/v1/trading/season/archives", nil, bearer(access)); list.status != http.StatusOK || seenURI != "/v1/trading/season/archives" {
		t.Fatalf("archives: got %d uri=%q", list.status, seenURI)
	}

	dl := h.do("GET", "/v1/trading/season/archives/abcdef0123456789/download?format=csv", nil, bearer(access))
	if dl.status != http.StatusOK || dl.header.Get("Content-Disposition") == "" || !strings.HasPrefix(dl.header.Get("Content-Type"), "text/csv") {
		t.Fatalf("download: got %d headers=%v", dl.status, dl.header)
	}
	if seenURI != "/v1/trading/season/archives/abcdef0123456789/download?format=csv" {
		t.Fatalf("unexpected download upstream: %q", seenURI)
	}
	if bad := h.do("GET", "/v1/trading/season/archives/..%2Fx/download", nil, bearer(access)); bad.status != http.StatusNotFound {
		t.Fatalf("bad archive id: got %d, want 404", bad.status)
	}
	if put := h.do("PUT", "/v1/trading/season/reset", map[string]any{}, bearer(access)); put.status != http.StatusNotFound {
		t.Fatalf("PUT reset: got %d, want 404", put.status)
	}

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
	if seenURI != "/v1/trading/performance/summary?origin=ai&seasonId=2" {
		t.Fatalf("performance forward: %q", seenURI)
	}
}
