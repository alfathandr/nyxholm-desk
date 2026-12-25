package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
)

func midtransFake(t *testing.T, key string) (*httptest.Server, *sync.Map, func() []string) {
	t.Helper()
	orders := &sync.Map{}
	var mu sync.Mutex
	var reqs []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		reqs = append(reqs, r.Method+" "+r.URL.Path)
		mu.Unlock()
		if u, _, _ := r.BasicAuth(); u != key {
			w.WriteHeader(401)
			_, _ = w.Write([]byte(`{"status_code":"401"}`))
			return
		}
		id := strings.TrimSuffix(strings.TrimPrefix(r.URL.Path, "/v2/"), "/status")
		if b, ok := orders.Load(id); ok {
			_, _ = w.Write([]byte(b.(string)))
			return
		}
		_, _ = w.Write([]byte(`{"status_code":"404"}`))
	}))
	t.Cleanup(srv.Close)
	return srv, orders, func() []string { mu.Lock(); defer mu.Unlock(); return append([]string(nil), reqs...) }
}

func TestRevenueThroughTheGateway(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	mt, orders, reqs := midtransFake(t, "good-key-123")
	h.feat.Rev.BaseProduction, h.feat.Rev.BaseSandbox = mt.URL, mt.URL

	for _, p := range []string{"/v1/revenue/summary", "/v1/revenue/connection"} {
		if r := h.do("GET", p, nil, nil); r.status != 401 {
			t.Fatalf("%s without a session: %d", p, r.status)
		}
	}
	if c := h.do("GET", "/v1/revenue/connection", nil, bearer(access)).json(t); c["connected"] != false {
		t.Fatalf("starts disconnected: %v", c)
	}
	if r := h.do("POST", "/v1/revenue/sync", nil, bearer(access)); r.status != 409 {
		t.Fatalf("sync without a key: %d", r.status)
	}

	body := map[string]any{"key": "good-key-123"}
	if r := h.do("PUT", "/v1/revenue/connection", body, bearer(access)); r.status != 403 && r.status != 400 {
		t.Fatalf("storing a key needs step-up: %d", r.status)
	}
	hdr := bearer(access)
	hdr["X-StepUp"] = h.stepUp(va, access)
	if r := h.do("PUT", "/v1/revenue/connection", map[string]any{"key": "wrong-key-123"}, hdr); r.status != 400 {
		t.Fatalf("a key Midtrans rejects: %d %s", r.status, r.body)
	}
	if r := h.do("PUT", "/v1/revenue/connection", body, hdr); r.status != 200 {
		t.Fatalf("connect: %d %s", r.status, r.body)
	}
	if strings.Contains(string(h.do("GET", "/v1/revenue/connection", nil, bearer(access)).body), "good-key-123") {
		t.Fatal("the key must never be returned")
	}
	if r := h.do("POST", "/v1/revenue/connection/test", nil, bearer(access)); r.status != 200 {
		t.Fatalf("test: %d", r.status)
	}

	orders.Store("INV-9", `{"status_code":"200","transaction_id":"t9","order_id":"INV-9","gross_amount":"250000.00","payment_type":"qris","transaction_time":"2026-03-10 09:00:00","transaction_status":"settlement","fraud_status":"accept"}`)
	add := h.do("POST", "/v1/revenue/orders", map[string]any{"orderIds": []string{"INV-9", "NOPE"}}, bearer(access)).json(t)
	if add["added"].(float64) != 1 || add["notFound"].(float64) != 1 {
		t.Fatalf("add orders: %v", add)
	}
	if r := h.do("POST", "/v1/revenue/orders", map[string]any{"orderIds": []string{"../x"}}, bearer(access)); r.status != 400 {
		t.Fatalf("bad order id: %d", r.status)
	}
	sum := h.do("GET", "/v1/revenue/summary?days=90", nil, bearer(access)).json(t)
	if sum["count"] == nil {
		t.Fatalf("summary shape: %v", sum)
	}
	if r := h.do("GET", "/v1/revenue/summary?days=500", nil, bearer(access)); r.status != 400 {
		t.Fatalf("days above 90: %d", r.status)
	}

	// The notification endpoint is public, trusts only the order id, and always answers 200.
	rec := httptest.NewRecorder()
	orders.Store("HOOK-1", `{"status_code":"200","transaction_id":"t1","order_id":"HOOK-1","gross_amount":"1000","payment_type":"gopay","transaction_time":"2026-03-10 09:00:00","transaction_status":"pending"}`)
	h.feat.MidtransHook().ServeHTTP(rec, httptest.NewRequest("POST", "/hooks/midtrans", strings.NewReader(`{"order_id":"HOOK-1","transaction_status":"settlement","gross_amount":"999999999"}`)))
	if rec.Code != 200 {
		t.Fatalf("hook: %d", rec.Code)
	}
	if i := h.do("GET", "/v1/revenue/connection", nil, bearer(access)).json(t); i["orders"].(float64) != 2 {
		t.Fatalf("hook should have stored the verified order: %v", i)
	}
	rec = httptest.NewRecorder()
	h.feat.MidtransHook().ServeHTTP(rec, httptest.NewRequest("POST", "/hooks/midtrans", strings.NewReader(`garbage`)))
	if rec.Code != 200 {
		t.Fatalf("garbage in, still 200: %d", rec.Code)
	}
	for _, r := range reqs() {
		if !strings.HasPrefix(r, "GET /v2/") {
			t.Fatalf("only read-only status calls may reach Midtrans: %s", r)
		}
	}
	if r := h.do("DELETE", "/v1/revenue/connection?purge=true", nil, bearer(access)); r.status != 204 {
		t.Fatalf("disconnect: %d", r.status)
	}
	if i := h.do("GET", "/v1/revenue/connection", nil, bearer(access)).json(t); i["connected"] != false || i["orders"].(float64) != 0 {
		t.Fatalf("after purge: %v", i)
	}
}
