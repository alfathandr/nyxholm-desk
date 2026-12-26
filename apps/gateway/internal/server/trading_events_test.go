package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax/wafake"
)

type deskLLMFake struct {
	delay   time.Duration
	content string
	calls   atomic.Int32
}

func (d *deskLLMFake) Invoke(ctx context.Context, role string, req tradingx.AIRouterRequest) (tradingx.AIRouterResult, error) {
	d.calls.Add(1)
	select {
	case <-time.After(d.delay):
	case <-ctx.Done():
		return tradingx.AIRouterResult{}, ctx.Err()
	}
	return tradingx.AIRouterResult{AIRouterRuntimeResult: tradingx.AIRouterRuntimeResult{Content: d.content, ModelName: "fake"}}, nil
}

func deskSetup(t *testing.T) (*harness, map[string]string, *deskPipe) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)
	waFake := wafake.New()
	t.Cleanup(waFake.Close)
	if _, err := h.wired.WASvc.Connect(context.Background(), waFake.URL, wafake.Key, true); err != nil {
		t.Fatal(err)
	}
	if res := h.do("POST", "/v1/trading/notifications/recipients", map[string]any{"label": "Owner", "number": "0812-3456-7890", "categories": []string{"execution", "system_health", "daily_report"}}, hdr); res.status != http.StatusCreated {
		t.Fatalf("recipient: %d %s", res.status, res.body)
	}
	if res := h.do("PUT", "/v1/trading/notifications/config", map[string]any{"enabled": true, "waSession": "main", "recipients": []string{}, "notifyOpen": true, "notifyClose": true, "notifySltp": true}, hdr); res.status != http.StatusOK {
		t.Fatalf("config: %d %s", res.status, res.body)
	}
	return h, hdr, h.feat.deskPipeline()
}

func fireDesk(h *harness, payload string) (int, string, string) {
	req := httptest.NewRequest(http.MethodPost, "/internal/trading/notifications/event", bytes.NewBufferString(payload))
	rec := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(rec, req)
	return rec.Code, rec.Body.String(), rec.Header().Get("X-Desk-Event-Id")
}

func waitDelivery(t *testing.T, h *harness, id string, want string) tradingx.DeskEvent {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		ev, err := tradingx.GetDeskEvent(context.Background(), h.st.DB, id)
		if err == nil && ev.WADeliveryStatus == want {
			return ev
		}
		if time.Now().After(deadline) {
			t.Fatalf("event %s status=%q want %q err=%v", id, ev.WADeliveryStatus, want, err)
		}
		time.Sleep(20 * time.Millisecond)
	}
}

const closePayload = `{"event":"position_closed","mode":"real","instrument":"XAUUSD","side":"sell","volume":"0.05","netPnl":"5.00","currency":"USD"}`

func TestDeskEventLogFirstWhenSendFails(t *testing.T) {
	h, _, p := deskSetup(t)
	p.send = func(ctx context.Context, session string, rec []string, text string) tradingNotificationTestResponse {
		var n int
		_ = h.st.DB.QueryRow(`SELECT COUNT(*) FROM desk_events`).Scan(&n)
		if n != 1 {
			t.Errorf("row must exist before WA send, count=%d", n)
		}
		return tradingNotificationTestResponse{FailedCount: 1, Results: []tradingNotificationDeliveryResult{{Recipient: "+62 812-••••-7890", Error: "boom"}}}
	}
	code, _, id := fireDesk(h, closePayload)
	if code != http.StatusOK || id == "" {
		t.Fatalf("code=%d id=%q", code, id)
	}
	ev := waitDelivery(t, h, id, tradingx.DeliveryFailed)
	if ev.Category != tradingx.CategoryExecution || ev.Severity != tradingx.DeskSeverityActionable || !strings.Contains(string(ev.WADeliveryDetail), "boom") || strings.Contains(string(ev.WADeliveryDetail), "6281234567890") {
		t.Fatalf("event: %+v detail=%s", ev, ev.WADeliveryDetail)
	}
}

func TestDeskEventInfoNotSent(t *testing.T) {
	h, hdr, p := deskSetup(t)
	sent := 0
	p.send = func(context.Context, string, []string, string) tradingNotificationTestResponse {
		sent++
		return tradingNotificationTestResponse{SentCount: 1, Results: []tradingNotificationDeliveryResult{{OK: true}}}
	}
	code, _, id := fireDesk(h, `{"event":"feed_stale","severity":"info","instrument":"XAUUSD"}`)
	if code != http.StatusNoContent || id == "" || sent != 0 {
		t.Fatalf("code=%d sent=%d", code, sent)
	}
	ev, _ := tradingx.GetDeskEvent(context.Background(), h.st.DB, id)
	if ev.WADeliveryStatus != tradingx.DeliverySkippedInfo || ev.Severity != tradingx.DeskSeverityInfo {
		t.Fatalf("got %+v", ev)
	}
	// sendInfoToWa=true lets INFO through.
	if res := h.do("PUT", "/v1/trading/events/settings", map[string]any{"sendInfoToWa": true}, hdr); res.status != http.StatusOK {
		t.Fatalf("settings: %d %s", res.status, res.body)
	}
	_, _, id = fireDesk(h, `{"event":"feed_stale","severity":"info","instrument":"XAUUSD"}`)
	waitDelivery(t, h, id, tradingx.DeliverySent)
}

func TestDeskComposerTimeoutAndCriticalBypass(t *testing.T) {
	h, hdr, p := deskSetup(t)
	fake := &deskLLMFake{delay: 3 * time.Second, content: "x"}
	p.composer.LLM = fake
	p.composer.Timeout = 150 * time.Millisecond
	p.send = func(_ context.Context, _ string, _ []string, text string) tradingNotificationTestResponse {
		return tradingNotificationTestResponse{SentCount: 1, Results: []tradingNotificationDeliveryResult{{OK: true}}}
	}
	if res := h.do("PUT", "/v1/trading/events/settings", map[string]any{"composerEnabled": true}, hdr); res.status != http.StatusOK {
		t.Fatalf("settings: %d", res.status)
	}
	start := time.Now()
	_, _, id := fireDesk(h, closePayload)
	ev := waitDelivery(t, h, id, tradingx.DeliverySent)
	if ev.Composer != "deterministic" || fake.calls.Load() != 1 || time.Since(start) > 2*time.Second || !strings.Contains(string(ev.WADeliveryDetail), "composer timeout") {
		t.Fatalf("composer=%q calls=%d detail=%s", ev.Composer, fake.calls.Load(), ev.WADeliveryDetail)
	}
	// CRITICAL never calls the LLM.
	_, _, id = fireDesk(h, `{"event":"feed_stale","severity":"critical","instrument":"XAUUSD"}`)
	waitDelivery(t, h, id, tradingx.DeliverySent)
	if fake.calls.Load() != 1 {
		t.Fatalf("critical event called the composer (%d calls)", fake.calls.Load())
	}
}

func TestDeskRouterFallbackWritesEvent(t *testing.T) {
	h, _, p := deskSetup(t)
	p.send = func(context.Context, string, []string, string) tradingNotificationTestResponse {
		return tradingNotificationTestResponse{SentCount: 1, Results: []tradingNotificationDeliveryResult{{OK: true}}}
	}
	hook := &deskRouterHook{p: p}
	hook.OnFallback(context.Background(), tradingx.AIRouterEvent{Role: tradingx.RoleFastScannerAndGuard, ToModel: "gemini-4-neon", Message: "Router AI mengalihkan Fast Scanner ke Neon karena kuota."})
	hook.OnAllFailed(context.Background(), &tradingx.AllModelsFailedError{Role: tradingx.RoleFastScannerAndGuard})
	deadline := time.Now().Add(5 * time.Second)
	for {
		evs, _, _ := tradingx.ListDeskEvents(context.Background(), h.st.DB, tradingx.DeskEventQuery{Category: tradingx.CategorySystemHealth})
		if len(evs) == 2 {
			names := evs[0].Event + "," + evs[1].Event
			if !strings.Contains(names, "router_fallback") || !strings.Contains(names, "llm_all_failed") {
				t.Fatalf("names %s", names)
			}
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("expected 2 events, got %d", len(evs))
		}
		time.Sleep(20 * time.Millisecond)
	}
}

func TestDeskEventsReadEndpoints(t *testing.T) {
	h, hdr, p := deskSetup(t)
	p.send = func(context.Context, string, []string, string) tradingNotificationTestResponse {
		return tradingNotificationTestResponse{SentCount: 1, Results: []tradingNotificationDeliveryResult{{OK: true}}}
	}
	var ids []string
	for i := 0; i < 3; i++ {
		_, _, id := fireDesk(h, closePayload)
		ids = append(ids, id)
	}
	fireDesk(h, `{"event":"feed_stale","severity":"warning","reason":"90 detik"}`)
	res := h.do("GET", "/v1/trading/events?category=execution&limit=2", nil, hdr)
	var list struct {
		Events     []tradingx.DeskEvent `json:"events"`
		NextCursor string               `json:"nextCursor"`
	}
	if err := json.Unmarshal(res.body, &list); err != nil || res.status != http.StatusOK || len(list.Events) != 2 || list.NextCursor == "" {
		t.Fatalf("list: %d %s", res.status, res.body)
	}
	res = h.do("GET", "/v1/trading/events?category=execution&limit=2&cursor="+list.NextCursor, nil, hdr)
	_ = json.Unmarshal(res.body, &list)
	if len(list.Events) != 1 || list.NextCursor != "" {
		t.Fatalf("page2: %s", res.body)
	}
	if res := h.do("GET", "/v1/trading/events/"+ids[0], nil, hdr); res.status != http.StatusOK {
		t.Fatalf("get: %d", res.status)
	}
	if res := h.do("GET", "/v1/trading/events/missing", nil, hdr); res.status != http.StatusNotFound {
		t.Fatalf("missing: %d", res.status)
	}
	if res := h.do("GET", "/v1/trading/events?severity=bogus", nil, hdr); res.status != http.StatusBadRequest {
		t.Fatalf("bad filter: %d", res.status)
	}
	if res := h.do("GET", "/v1/trading/events?q=90+detik", nil, hdr); !strings.Contains(string(res.body), "feed_stale") {
		t.Fatalf("text search: %s", res.body)
	}
	// Internal read path.
	req := httptest.NewRequest(http.MethodGet, "/internal/trading/events?category=system_health", nil)
	rec := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "feed_stale") {
		t.Fatalf("internal: %d %s", rec.Code, rec.Body.String())
	}
	if res := h.do("GET", "/v1/trading/events/settings", nil, hdr); !strings.Contains(string(res.body), `"composerEnabled":false`) {
		t.Fatalf("settings: %s", res.body)
	}
}

func TestSanitizeKeepsPositionIDMasksReason(t *testing.T) {
	raw := []byte(`{"positionId":"628123456789012","reason":"gagal kirim ke 0812-3456-7890"}`)
	out := string(tradingx.RedactJSON(raw))
	if !strings.Contains(out, `"positionId":"628123456789012"`) || strings.Contains(out, "3456-7890") {
		t.Fatalf("unexpected redaction: %s", out)
	}
	if got := tradingx.SanitizeFreeText("telepon +62 812 3456 7890"); strings.Contains(got, "3456") {
		t.Fatalf("leak: %s", got)
	}
}
