package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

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

func TestTradingRealWriteRateLimitPerMinute(t *testing.T) {
	h, hdr, _, _ := guardHarness(t)
	clock := time.Date(2026, 12, 13, 3, 0, 0, 0, time.UTC)
	h.feat.tradingWriteLimiter().SetClock(func() time.Time { return clock })

	for i := 0; i < tradingWritePerMinute; i++ {
		if r := h.do("POST", "/v1/trading/positions", guardOpenBody, hdr); r.status != http.StatusAccepted {
			t.Fatalf("write %d: %d %s", i, r.status, r.body)
		}
	}
	r := h.do("POST", "/v1/trading/positions", guardOpenBody, hdr)
	if r.status != http.StatusTooManyRequests || r.json(t)["code"] != CodeTradingWriteRateLimited {
		t.Fatalf("11th write: %d %s", r.status, r.body)
	}
	if ra := r.header.Get("Retry-After"); ra == "" || ra == "0" {
		t.Fatalf("Retry-After missing: %q", ra)
	}
	if !strings.Contains(string(r.body), "Terlalu banyak aksi order real") {
		t.Fatalf("message must be Indonesian: %s", r.body)
	}
	// Modify and place order share the same budget.
	for _, c := range []struct{ method, path string }{
		{"PATCH", "/v1/trading/orders/77"},
		{"POST", "/v1/trading/orders"},
	} {
		body := map[string]any{"orderType": "sltp", "stopLoss": "2640.00"}
		if rr := h.do(c.method, c.path, body, hdr); rr.status != http.StatusTooManyRequests {
			t.Fatalf("%s %s must be limited: %d %s", c.method, c.path, rr.status, rr.body)
		}
	}
	// Leaving the market stays possible, however often.
	for i := 0; i <= tradingWritePerMinute; i++ {
		for _, path := range []string{"/v1/trading/positions/9001", "/v1/trading/orders/77"} {
			if rr := h.do("DELETE", path, nil, hdr); rr.status != http.StatusAccepted {
				t.Fatalf("DELETE %s must not be limited: %d %s", path, rr.status, rr.body)
			}
		}
	}
	// Reads and the kill switch stay available.
	if rr := h.do("GET", "/v1/trading/status", nil, hdr); rr.status != http.StatusOK {
		t.Fatalf("status: %d", rr.status)
	}
	if rr := h.do("POST", "/v1/trading/kill-switch", map[string]any{"reason": "darurat"}, hdr); rr.status != http.StatusOK {
		t.Fatalf("kill switch must not be limited: %d %s", rr.status, rr.body)
	}
	// After the window the session can write again.
	clock = clock.Add(61 * time.Second)
	if rr := h.do("POST", "/v1/trading/positions", guardOpenBody, hdr); rr.status != http.StatusAccepted {
		t.Fatalf("after window: %d %s", rr.status, rr.body)
	}
}

func TestTradingClosingDoesNotSpendTheOpenBudget(t *testing.T) {
	h, hdr, _, _ := guardHarness(t)
	clock := time.Date(2026, 12, 13, 3, 0, 0, 0, time.UTC)
	h.feat.tradingWriteLimiter().SetClock(func() time.Time { return clock })
	for i := 0; i < tradingWritePerMinute; i++ {
		for _, path := range []string{"/v1/trading/positions/9001", "/v1/trading/orders/77"} {
			if r := h.do("DELETE", path, nil, hdr); r.status != http.StatusAccepted {
				t.Fatalf("DELETE %s: %d %s", path, r.status, r.body)
			}
		}
	}
	if r := h.do("POST", "/v1/trading/positions", guardOpenBody, hdr); r.status != http.StatusAccepted {
		t.Fatalf("open after closing: %d %s", r.status, r.body)
	}
}

func TestTradingRealWriteRateLimitPerHour(t *testing.T) {
	h, hdr, _, _ := guardHarness(t)
	clock := time.Date(2026, 12, 13, 3, 0, 0, 0, time.UTC)
	h.feat.tradingWriteLimiter().SetClock(func() time.Time { return clock })
	for i := 0; i < tradingWritePerHour; i++ {
		if i > 0 && i%tradingWritePerMinute == 0 {
			clock = clock.Add(61 * time.Second)
		}
		if r := h.do("POST", "/v1/trading/positions", guardOpenBody, hdr); r.status != http.StatusAccepted {
			t.Fatalf("write %d: %d %s", i, r.status, r.body)
		}
	}
	clock = clock.Add(61 * time.Second)
	r := h.do("POST", "/v1/trading/positions", guardOpenBody, hdr)
	if r.status != http.StatusTooManyRequests {
		t.Fatalf("61st write in an hour: %d %s", r.status, r.body)
	}
}

func TestTradingWithoutAccountIsNotLimitedOrAnnounced(t *testing.T) {
	h, hdr, mode, sent := guardHarness(t)
	mode.Store("none")
	for i := 0; i < tradingWritePerMinute+5; i++ {
		if r := h.do("POST", "/v1/trading/positions", guardOpenBody, hdr); r.status != http.StatusAccepted {
			t.Fatalf("write %d: %d %s", i, r.status, r.body)
		}
	}
	time.Sleep(200 * time.Millisecond)
	if got := sent.snapshot(); len(got) != 0 {
		t.Fatalf("actions without an account must not alert: %v", got)
	}
}

func TestTradingRealManualActionsSendWhatsApp(t *testing.T) {
	h, hdr, _, sent := guardHarness(t)

	if r := h.do("POST", "/v1/trading/positions", guardOpenBody, hdr); r.status != http.StatusAccepted {
		t.Fatalf("open: %d %s", r.status, r.body)
	}
	if r := h.do("DELETE", "/v1/trading/positions/9001?volume=0.02", nil, hdr); r.status != http.StatusAccepted {
		t.Fatalf("close: %d %s", r.status, r.body)
	}
	if r := h.do("PATCH", "/v1/trading/orders/77", map[string]any{"stopLoss": "2645.25", "takeProfit": "2670.00"}, hdr); r.status != http.StatusAccepted {
		t.Fatalf("modify: %d %s", r.status, r.body)
	}
	if r := h.do("POST", "/v1/trading/kill-switch", map[string]any{"reason": "uji"}, hdr); r.status != http.StatusOK {
		t.Fatalf("kill: %d %s", r.status, r.body)
	}
	texts := waitTexts(t, sent, 4)
	joined := strings.Join(texts, "\n---\n")
	for _, want := range []string{
		"buka posisi BUY 0.05 lot XAUUSD", "SL 2640.50", "TP 2660.00",
		"tutup sebagian posisi", "0.02 lot", "ID 9001",
		"ubah SL/TP atau harga order", "SL 2645.25", "TP 2670.00",
		"kill switch", "2 posisi ditutup dan 1 order dibatalkan",
		"WIB", "Aksi manual dari sesi web",
	} {
		if !strings.Contains(joined, want) {
			t.Fatalf("missing %q in:\n%s", want, joined)
		}
	}
	for _, bad := range []string{"081234567890", "6281234567890", "0812-3456-7890", "—", "–", "Bearer"} {
		if strings.Contains(joined, bad) {
			t.Fatalf("message leaks or breaks style (%q):\n%s", bad, joined)
		}
	}
	// Desk event rows: execution category, actionable for orders and critical for the kill switch.
	evs, _, err := tradingx.ListDeskEvents(h.own(), h.st.DB, tradingx.DeskEventQuery{Limit: 20})
	if err != nil {
		t.Fatal(err)
	}
	sev := map[string]int{}
	for _, e := range evs {
		if e.Event == tradingx.ManualOrderActionEvent {
			sev[e.Severity]++
			if e.Category != tradingx.CategoryExecution {
				t.Fatalf("category: %+v", e)
			}
		}
	}
	if sev[tradingx.DeskSeverityActionable] != 3 || sev[tradingx.DeskSeverityCritical] != 1 {
		t.Fatalf("severities: %v", sev)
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
