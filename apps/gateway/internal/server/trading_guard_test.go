package server

import (
	"context"
	"encoding/json"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

type guardSent struct {
	mu    sync.Mutex
	texts []string
}

func (g *guardSent) add(text string) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.texts = append(g.texts, text)
}

func (g *guardSent) snapshot() []string {
	g.mu.Lock()
	defer g.mu.Unlock()
	return append([]string(nil), g.texts...)
}

// guardHarness wires a fake engine (mode switchable), a fake OpenWA and a recording WhatsApp sender.
func guardHarness(t *testing.T) (*harness, map[string]string, *atomic.Value, *guardSent) {
	t.Helper()
	var mode atomic.Value
	mode.Store("real")
	var engineCalls atomic.Int32
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.URL.Path == "/healthz":
			_, _ = w.Write([]byte(`{"status":"ok"}`))
		case r.URL.Path == "/v1/trading/mode" && r.Method == http.MethodPut:
			var in struct {
				Mode string `json:"mode"`
			}
			_ = json.NewDecoder(r.Body).Decode(&in)
			mode.Store(in.Mode)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"mode": in.Mode, "instrument": "XAUUSD", "exnessConnected": true,
				"marketFeedSource": "exness_ws", "realAccountConfigured": true, "autopilotPhase": "off", "haltActive": false,
			})
		case r.URL.Path == "/v1/trading/status":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"mode": mode.Load(), "instrument": "XAUUSD", "exnessConnected": true,
				"marketFeedSource": "exness_ws", "realAccountConfigured": true, "autopilotPhase": "off", "haltActive": false,
			})
		case r.URL.Path == "/v1/trading/kill-switch":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"autopilotState": "OFF", "haltActive": true, "closedPositions": 2, "cancelledOrders": 1,
				"timestamp": "2026-12-13T03:00:00Z",
			})
		case r.URL.Path == "/v1/trading/kill-switch/reset" && r.Method == http.MethodPost:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"haltActive": false, "wasActive": true, "previousReason": "uji",
				"timestamp": "2026-12-13T03:01:00Z",
			})
		case strings.HasPrefix(r.URL.Path, "/v1/trading/positions") || strings.HasPrefix(r.URL.Path, "/v1/trading/orders"):
			engineCalls.Add(1)
			w.WriteHeader(http.StatusAccepted)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"operationId": "op-1", "status": "accepted", "mode": mode.Load(), "positionId": "9001",
			})
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(engine.Close)

	h := newTradingHarness(t, engine.URL)
	access := h.onboard()
	hdr := bearer(access)
	h.whatsApp()
	h.notify(hdr, "0812-3456-7890", "execution")
	sent := &guardSent{}
	p := h.feat.deskPipeline()
	p.send = func(_ context.Context, _, text string) string {
		sent.add(text)
		return ""
	}
	return h, hdr, &mode, sent
}

func waitTexts(t *testing.T, g *guardSent, n int) []string {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		if got := g.snapshot(); len(got) >= n {
			return got
		}
		if time.Now().After(deadline) {
			t.Fatalf("want %d WhatsApp messages, got %d: %v", n, len(g.snapshot()), g.snapshot())
		}
		time.Sleep(20 * time.Millisecond)
	}
}

var guardOpenBody = map[string]any{"instrument": "XAUUSD", "side": "buy", "volume": "0.05", "stopLoss": "2640.50", "takeProfit": "2660.00"}

// Orders by hand are neither counted nor announced, however many there are.
func TestManualOrdersHaveNoLimitAndNoMessage(t *testing.T) {
	h, hdr, _, sent := guardHarness(t)
	for i := range 70 {
		if r := h.do("POST", "/v1/trading/positions", guardOpenBody, hdr); r.status != http.StatusAccepted {
			t.Fatalf("order %d: %d %s", i, r.status, r.body)
		}
	}
	noStop := map[string]any{"side": "sell", "volume": "0.01"}
	for _, c := range []struct {
		method, path string
		body         any
	}{
		{"POST", "/v1/trading/positions", noStop},
		{"DELETE", "/v1/trading/positions/9001?volume=0.02", nil},
		{"POST", "/v1/trading/orders", map[string]any{"orderType": "sltp", "positionId": "9001", "stopLoss": "2640.00"}},
		{"PATCH", "/v1/trading/orders/77", map[string]any{"stopLoss": "2645.25", "takeProfit": "2670.00"}},
		{"DELETE", "/v1/trading/orders/77", nil},
	} {
		if r := h.do(c.method, c.path, c.body, hdr); r.status != http.StatusAccepted {
			t.Fatalf("%s %s: %d %s", c.method, c.path, r.status, r.body)
		}
	}
	// The kill switch is announced, once. Nothing sent before it means the orders above were silent.
	if r := h.do("POST", "/v1/trading/kill-switch", map[string]any{"reason": "uji"}, hdr); r.status != http.StatusOK {
		t.Fatalf("kill: %d %s", r.status, r.body)
	}
	texts := waitTexts(t, sent, 1)
	if len(texts) != 1 || !strings.Contains(texts[0], "2 posisi ditutup dan 1 order dibatalkan") {
		t.Fatalf("messages: %v", texts)
	}
	evs, _, err := tradingx.ListDeskEvents(h.own(), h.st.DB, tradingx.DeskEventQuery{Limit: 20})
	if err != nil || len(evs) != 1 || evs[0].Event != tradingx.KillSwitchEvent || evs[0].Severity != tradingx.DeskSeverityCritical {
		t.Fatalf("events: %+v %v", evs, err)
	}
}

// Every user's messages go to that user's own number, through the one OpenWA session of the admin.
func TestUsersShareTheOpenWAOfTheAdmin(t *testing.T) {
	h, hdr, _, _ := guardHarness(t)
	h.svc.HasEngine = func(context.Context, *db.User) (bool, error) { return true, nil }
	var mu sync.Mutex
	got := map[string]int{}
	h.feat.deskPipeline().send = func(_ context.Context, number, _ string) string {
		mu.Lock()
		defer mu.Unlock()
		got[number]++
		return ""
	}
	friend, access := h.friend("teman@example.com")
	friend.notify(bearer(access), "0857-1111-2222", "execution")
	for _, who := range []struct {
		h   *harness
		hdr map[string]string
	}{{h, hdr}, {friend, bearer(access)}} {
		if r := who.h.do("POST", "/v1/trading/kill-switch", map[string]any{"reason": "uji"}, who.hdr); r.status != http.StatusOK {
			t.Fatalf("kill: %d %s", r.status, r.body)
		}
	}
	deadline := time.Now().Add(5 * time.Second)
	for {
		mu.Lock()
		n, all := len(got), maps.Clone(got)
		mu.Unlock()
		if n == 2 && all["6281234567890"] == 1 && all["6285711112222"] == 1 {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("sent to: %v", all)
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// null takes a Stop Loss away, a missing field leaves it: the engine must see which of the two was sent.
func TestForwardedRequestsArriveUnchanged(t *testing.T) {
	type call struct{ uri, body, key string }
	var mu sync.Mutex
	var last call
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		// The gateway asks for the rupiah rate by itself, at any moment.
		if r.URL.Path != "/v1/trading/quote" {
			mu.Lock()
			last = call{r.Method + " " + r.URL.RequestURI(), string(raw), r.Header.Get("Idempotency-Key")}
			mu.Unlock()
		}
		w.Header().Set("Content-Type", "application/json")
		if strings.HasSuffix(r.URL.Path, "/deposit") {
			w.WriteHeader(http.StatusUnprocessableEntity)
			_, _ = w.Write([]byte(`{"title":"Deposit refused","status":422,"code":"demo_only","detail":"Hanya akun demo."}`))
			return
		}
		w.WriteHeader(http.StatusAccepted)
		_, _ = w.Write([]byte(`{"operationId":"op-1","status":"accepted","mode":"real"}`))
	}))
	t.Cleanup(engine.Close)
	h := newTradingHarness(t, engine.URL)
	hdr := bearer(h.onboard())
	hdr["Idempotency-Key"] = "niat-0001"
	for _, c := range []struct{ method, path, body string }{
		{"PATCH", "/v1/trading/orders/77", `{"stopLoss":null}`},
		{"PATCH", "/v1/trading/orders/77", `{"takeProfit":"2660.00"}`},
		{"POST", "/v1/trading/positions/close-many", `{"which":"profit"}`},
		{"POST", "/v1/trading/positions/9001/close-by", `{"positionId":"9002"}`},
		{"PUT", "/v1/trading/positions/9001/trailing", `{"distance":"5"}`},
		{"DELETE", "/v1/trading/positions/9001/trailing", ""},
		{"PUT", "/v1/trading/positions/9001/scale-out", `{"targetPrice":"2670.00","closeVolume":"0.05","moveSlToBe":true}`},
		{"DELETE", "/v1/trading/positions/9001/scale-out", ""},
		{"GET", "/v1/trading/history/orders?limit=20", ""},
		{"GET", "/v1/trading/journal?from=2026-01-01&limit=50", ""},
		{"GET", "/v1/trading/journal/9001", ""},
		{"PUT", "/v1/trading/journal/9001", `{"note":"` + strings.Repeat("é", 2000) + `","rating":4,"tags":["FOMO"]}`},
		{"PUT", "/v1/trading/journal/days/2026-01-05", `{"note":"tenang"}`},
	} {
		var body any
		if c.body != "" {
			body = []byte(c.body)
		}
		r := h.do(c.method, c.path, body, hdr)
		want := call{c.method + " " + c.path, c.body, "niat-0001"}
		mu.Lock()
		got := last
		mu.Unlock()
		if r.status != http.StatusAccepted || got != want {
			t.Errorf("%s %s: %d %s, engine got %+v", c.method, c.path, r.status, r.body, got)
		}
	}
	r := h.do("POST", "/v1/trading/exness-account/deposit", map[string]any{"amount": "10"}, hdr)
	if r.status != 422 || code(r) != "demo_only" || !strings.Contains(string(r.body), "Hanya akun demo.") {
		t.Fatalf("refusal: %d %s", r.status, r.body)
	}
	if r := h.do("POST", "/v1/trading/positions/close-many", []byte(`{`), hdr); r.status != http.StatusBadRequest {
		t.Fatalf("broken JSON: %d", r.status)
	}
}

func TestTradingKillSwitchReset(t *testing.T) {
	h, hdr, _, _ := guardHarness(t)
	if r := h.do("POST", "/v1/trading/kill-switch/reset", nil, nil); r.status != http.StatusUnauthorized {
		t.Fatalf("reset without session must be 401, got %d %s", r.status, r.body)
	}
	if r := h.do("GET", "/v1/trading/kill-switch/reset", nil, hdr); r.status != http.StatusMethodNotAllowed {
		t.Fatalf("GET reset must be 405, got %d %s", r.status, r.body)
	}
	if r := h.do("POST", "/v1/trading/kill-switch/reset", map[string]any{"reason": "manual"}, hdr); r.status != http.StatusOK {
		t.Fatalf("POST reset: %d %s", r.status, r.body)
	} else if !strings.Contains(string(r.body), `"haltActive":false`) || !strings.Contains(string(r.body), `"wasActive":true`) {
		t.Fatalf("unexpected reset body: %s", r.body)
	}
}
