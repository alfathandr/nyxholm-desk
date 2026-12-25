package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
)

type researchSeen struct {
	mu                  sync.Mutex
	method, path, query string
	body                string
	calls               int
}

func (s *researchSeen) get() (string, string, string, string, int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.method, s.path, s.query, s.body, s.calls
}

func TestTradingResearchHandlerPassthrough(t *testing.T) {
	seen := &researchSeen{}
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		research := false
		for _, pre := range []string{"/v1/trading/journal", "/v1/trading/hypotheses", "/v1/trading/playbook"} {
			research = research || strings.HasPrefix(r.URL.Path, pre)
		}
		if !research { // background callers (FX quote, status) are not part of this test
			http.NotFound(w, r)
			return
		}
		b, _ := io.ReadAll(r.Body)
		seen.mu.Lock()
		seen.method, seen.path, seen.query, seen.body = r.Method, r.URL.Path, r.URL.RawQuery, string(b)
		seen.calls++
		seen.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.URL.Path == "/v1/trading/journal/2026-03-09":
			w.WriteHeader(http.StatusNotFound)
			_, _ = w.Write([]byte(`{"detail":"jurnal untuk tanggal ini belum ada"}`))
		case r.URL.Path == "/v1/trading/journal/generate":
			w.WriteHeader(http.StatusAccepted)
			_, _ = w.Write([]byte(`{"accepted":true,"running":false,"accountKey":"acc-1","wibDate":"2026-03-10"}`))
		default:
			_, _ = w.Write([]byte(`{"accountKey":"acc-1","researchJournals":[],"hypotheses":[],"rules":[]}`))
		}
	}))
	defer engine.Close()

	h := newTradingHarness(t, engine.URL)

	for _, p := range []string{"/v1/trading/journal", "/v1/trading/hypotheses", "/v1/trading/playbook"} {
		if r := h.do("GET", p, nil, nil); r.status != http.StatusUnauthorized {
			t.Fatalf("unauthenticated GET %s: got %d, want 401", p, r.status)
		}
	}
	if _, _, _, _, calls := seen.get(); calls != 0 {
		t.Fatalf("engine reached without a session: %d calls", calls)
	}

	_, access := h.onboard()
	auth := bearer(access)

	res := h.do("GET", "/v1/trading/journal?accountKey=active&from=2026-03-01&to=2026-03-31", nil, auth)
	if res.status != http.StatusOK {
		t.Fatalf("GET journal: got %d %s", res.status, res.body)
	}
	if m, p, q, _, _ := seen.get(); m != http.MethodGet || p != "/v1/trading/journal" || q != "accountKey=active&from=2026-03-01&to=2026-03-31" {
		t.Fatalf("unexpected upstream GET: %s %s ?%s", m, p, q)
	}
	if got := res.header.Get("Cache-Control"); got != "no-store" {
		t.Fatalf("Cache-Control: got %q", got)
	}
	if res.json(t)["accountKey"] != "acc-1" {
		t.Fatalf("unexpected body: %s", res.body)
	}

	if r := h.do("GET", "/v1/trading/journal/2026-03-09", nil, auth); r.status != http.StatusNotFound {
		t.Fatalf("missing day: got %d %s, want 404", r.status, r.body)
	} else if !strings.Contains(string(r.body), "belum ada") {
		t.Fatalf("upstream detail lost: %s", r.body)
	}

	gen := h.do("POST", "/v1/trading/journal/generate?wait=false", map[string]any{"wibDate": "2026-03-10"}, auth)
	if gen.status != http.StatusAccepted {
		t.Fatalf("POST generate: got %d %s, want 202", gen.status, gen.body)
	}
	if m, _, q, b, _ := seen.get(); m != http.MethodPost || q != "wait=false" || !strings.Contains(b, `"wibDate":"2026-03-10"`) {
		t.Fatalf("unexpected upstream POST: %s ?%s %s", m, q, b)
	}

	if r := h.do("GET", "/v1/trading/hypotheses?status=CANDIDATE", nil, auth); r.status != http.StatusOK {
		t.Fatalf("GET hypotheses: got %d", r.status)
	}
	if r := h.do("POST", "/v1/trading/hypotheses/h1/retire", nil, auth); r.status != http.StatusOK {
		t.Fatalf("POST retire: got %d %s", r.status, r.body)
	}
	if _, p, _, _, _ := seen.get(); p != "/v1/trading/hypotheses/h1/retire" {
		t.Fatalf("unexpected retire path: %s", p)
	}
	if r := h.do("POST", "/v1/trading/playbook", map[string]any{"ruleMd": "Tidak entry saat NFP"}, auth); r.status != http.StatusOK {
		t.Fatalf("POST playbook: got %d %s", r.status, r.body)
	}
	if r := h.do("DELETE", "/v1/trading/playbook/r1?accountKey=active", nil, auth); r.status != http.StatusOK {
		t.Fatalf("DELETE playbook: got %d %s", r.status, r.body)
	}
	if m, p, q, _, _ := seen.get(); m != http.MethodDelete || p != "/v1/trading/playbook/r1" || q != "accountKey=active" {
		t.Fatalf("unexpected upstream DELETE: %s %s ?%s", m, p, q)
	}

	_, _, _, _, before := seen.get()
	cases := []struct {
		method, path string
		want         int
	}{
		{"DELETE", "/v1/trading/journal", http.StatusMethodNotAllowed},
		{"POST", "/v1/trading/hypotheses", http.StatusMethodNotAllowed},
		{"GET", "/v1/trading/hypotheses/h1/retire", http.StatusMethodNotAllowed},
		{"POST", "/v1/trading/hypotheses/h1/delete", http.StatusNotFound},
		{"GET", "/v1/trading/playbook/r1", http.StatusMethodNotAllowed},
		{"GET", "/v1/trading/journal/a/b", http.StatusNotFound},
	}
	for _, c := range cases {
		if r := h.do(c.method, c.path, nil, auth); r.status != c.want {
			t.Fatalf("%s %s: got %d, want %d", c.method, c.path, r.status, c.want)
		}
	}
	big := strings.Repeat("a", (64<<10)+1)
	if r := h.do("POST", "/v1/trading/playbook", map[string]any{"ruleMd": big}, auth); r.status != http.StatusRequestEntityTooLarge {
		t.Fatalf("oversized POST: got %d, want 413", r.status)
	}
	if _, _, _, _, after := seen.get(); after != before {
		t.Fatalf("rejected requests reached the engine: %d extra calls", after-before)
	}
}

func TestResearchRouteTable(t *testing.T) {
	ok := []struct{ m, p string }{
		{"GET", "/v1/trading/journal"},
		{"HEAD", "/v1/trading/journal/2026-03-10"},
		{"POST", "/v1/trading/journal/generate"},
		{"GET", "/v1/trading/hypotheses"},
		{"POST", "/v1/trading/hypotheses/abc/attach-backtest"},
		{"GET", "/v1/trading/playbook"},
		{"POST", "/v1/trading/playbook"},
		{"DELETE", "/v1/trading/playbook/abc"},
	}
	for _, c := range ok {
		if got, _ := researchRoute(c.m, c.p); !got {
			t.Fatalf("%s %s should be allowed", c.m, c.p)
		}
	}
	bad := []struct{ m, p string }{
		{"GET", "/v1/trading/journal/../status"},
		{"GET", "/v1/trading/positions"},
		{"DELETE", "/v1/trading/hypotheses/abc"},
		{"POST", "/v1/trading/journal/2026-03-10"},
	}
	for _, c := range bad {
		if got, _ := researchRoute(c.m, c.p); got {
			t.Fatalf("%s %s should be rejected", c.m, c.p)
		}
	}
}

func TestTradingResearchValidatesAccountKey(t *testing.T) {
	seen := &researchSeen{}
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasPrefix(r.URL.Path, "/v1/trading/journal") {
			seen.mu.Lock()
			seen.calls++
			seen.mu.Unlock()
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"researchJournals":[]}`))
	}))
	defer engine.Close()
	h := newTradingHarness(t, engine.URL)
	_, access := h.onboard()
	hdr := bearer(access)
	acc, err := h.feat.ExnessAcct.Create(t.Context(), exnessInput("Utama"))
	if err != nil {
		t.Fatal(err)
	}
	for _, q := range []string{"", "?accountKey=active", "?accountKey=" + acc.ID} {
		if r := h.do("GET", "/v1/trading/journal"+q, nil, hdr); r.status != http.StatusOK {
			t.Fatalf("query %q: got %d %s", q, r.status, r.body)
		}
	}
	before := seen.calls
	for _, q := range []string{"?accountKey=unknown", "?accountKey=..%2Fadmin", "?accountKey=ACTIVE"} {
		if r := h.do("GET", "/v1/trading/journal"+q, nil, hdr); r.status != http.StatusBadRequest {
			t.Fatalf("query %q: got %d %s", q, r.status, r.body)
		}
	}
	if seen.calls != before {
		t.Fatal("invalid accountKey must not reach the engine")
	}
}

func TestTradingResearchDefaultAccountKeyFollowsMode(t *testing.T) {
	var mode atomic.Value
	mode.Store("demo_sim")
	seen := &researchSeen{}
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.URL.Path == "/v1/trading/status":
			_, _ = w.Write([]byte(`{"mode":"` + mode.Load().(string) + `","instrument":"XAUUSD"}`))
		case strings.HasPrefix(r.URL.Path, "/v1/trading/journal"):
			seen.mu.Lock()
			seen.query = r.URL.RawQuery
			seen.calls++
			seen.mu.Unlock()
			_, _ = w.Write([]byte(`{"researchJournals":[]}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer engine.Close()
	h := newTradingHarness(t, engine.URL)
	_, access := h.onboard()
	hdr := bearer(access)

	// Demo active: "default" is rewritten to "active" and other query parameters survive.
	if r := h.do("GET", "/v1/trading/journal?accountKey=default&from=2026-03-01", nil, hdr); r.status != http.StatusOK {
		t.Fatalf("demo default: %d %s", r.status, r.body)
	}
	if _, _, q, _, calls := seen.get(); calls != 1 || q != "accountKey=active&from=2026-03-01" {
		t.Fatalf("engine saw calls=%d query=%q", calls, q)
	}

	// Real active: refused with 400 in Indonesian and the engine is not asked.
	mode.Store("real")
	r := h.do("GET", "/v1/trading/journal?accountKey=default", nil, hdr)
	if r.status != http.StatusBadRequest || !strings.Contains(string(r.body), "hanya untuk akun demo") {
		t.Fatalf("real default: %d %s", r.status, r.body)
	}
	if _, _, _, _, calls := seen.get(); calls != 1 {
		t.Fatalf("engine reached for a refused accountKey: %d calls", calls)
	}
	// "active" keeps working in real mode.
	if r := h.do("GET", "/v1/trading/journal?accountKey=active", nil, hdr); r.status != http.StatusOK {
		t.Fatalf("real active: %d %s", r.status, r.body)
	}
}
