package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax/wafake"
)

func TestTradingWhatsAppNotificationsEndToEnd(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)

	// Start fake OpenWA instance and create a second session so multi-session dropdown is exercised
	waFake := wafake.New()
	defer waFake.Close()
	if _, err := h.wired.WASvc.Connect(context.Background(), waFake.URL, wafake.Key, true); err != nil {
		t.Fatalf("connect fake openwa: %v", err)
	}
	// Create second OpenWA session ("desk-2")
	code, _, _, err := h.wired.WASvc.Proxy(context.Background(), http.MethodPost, "/api/sessions", "", []byte(`{"name":"Desk 2"}`), "application/json")
	if err != nil || code != http.StatusCreated {
		t.Fatalf("create second session failed: code=%d err=%v", code, err)
	}

	// 1. GET /v1/trading/notifications/config lists OpenWA connection + both sessions
	getRes := h.do("GET", "/v1/trading/notifications/config", nil, hdr)
	if getRes.status != http.StatusOK {
		t.Fatalf("GET config status=%d body=%s", getRes.status, string(getRes.body))
	}
	var cfgResp struct {
		WAConnected bool `json:"waConnected"`
		Sessions    []struct {
			ID     string `json:"id"`
			Name   string `json:"name"`
			Phone  string `json:"phone"`
			Status string `json:"status"`
		} `json:"sessions"`
	}
	if err := json.Unmarshal(getRes.body, &cfgResp); err != nil {
		t.Fatalf("unmarshal config: %v", err)
	}
	if !cfgResp.WAConnected || len(cfgResp.Sessions) != 2 {
		t.Fatalf("expected waConnected=true and 2 sessions, got %+v", cfgResp)
	}

	// 2. PUT /v1/trading/notifications/config saves chosen session + multiple recipients
	putRes := h.do("PUT", "/v1/trading/notifications/config", map[string]any{
		"enabled":     true,
		"waSession":   "main",
		"recipients":  []string{"081111111111", "+62 822-2222-2222"},
		"notifyOpen":  true,
		"notifyClose": true,
		"notifySltp":  true,
	}, hdr)
	if putRes.status != http.StatusOK {
		t.Fatalf("PUT config status=%d body=%s", putRes.status, string(putRes.body))
	}
	if strings.Contains(string(putRes.body), "6281111111111") || !strings.Contains(string(putRes.body), `"recipientCount":2`) {
		t.Fatalf("expected masked/hidden recipients and recipientCount=2 in PUT response: %s", string(putRes.body))
	}
	listRes := h.do("GET", "/v1/trading/notifications/recipients", nil, hdr)
	if listRes.status != http.StatusOK || strings.Contains(string(listRes.body), "6281111111111") || !strings.Contains(string(listRes.body), "+62 811-••••-1111") {
		t.Fatalf("expected masked recipients list: %d %s", listRes.status, string(listRes.body))
	}

	// 3. POST /v1/trading/notifications/test dispatches via chosen session to both numbers
	testRes := h.do("POST", "/v1/trading/notifications/test", map[string]any{
		"enabled":     true,
		"waSession":   "main",
		"recipients":  []string{"6281111111111", "6282222222222"},
		"notifyOpen":  true,
		"notifyClose": true,
		"notifySltp":  true,
	}, hdr)
	if testRes.status != http.StatusOK {
		t.Fatalf("POST test status=%d body=%s", testRes.status, string(testRes.body))
	}
	var testOut struct {
		OK          bool `json:"ok"`
		SentCount   int  `json:"sentCount"`
		FailedCount int  `json:"failedCount"`
	}
	_ = json.Unmarshal(testRes.body, &testOut)
	if !testOut.OK || testOut.SentCount != 2 || testOut.FailedCount != 0 {
		t.Fatalf("expected test send 2/2 ok, got %+v body=%s", testOut, string(testRes.body))
	}

	// 4. Internal event bridge: position_opened, sltp_modified (BE+), and position_closed dispatch to both recipients
	openPayload := `{"event":"position_opened","mode":"demo_sim","instrument":"XAUUSD","side":"buy","volume":"0.05","positionId":"sim-pos-1","entryPrice":"2640.00","stopLoss":"2635.00","takeProfit":"2650.00","source":"manual"}`
	reqOpen := httptest.NewRequest(http.MethodPost, "/internal/trading/notifications/event", bytes.NewBufferString(openPayload))
	recOpen := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(recOpen, reqOpen)
	if recOpen.Code != http.StatusOK || !strings.Contains(recOpen.Body.String(), `"sentCount":2`) {
		t.Fatalf("expected 200 with sentCount:2 for position_opened, got %d %s", recOpen.Code, recOpen.Body.String())
	}

	sltpPayload := `{"event":"sltp_modified","mode":"demo_sim","instrument":"XAUUSD","side":"buy","volume":"0.05","positionId":"sim-pos-1","entryPrice":"2640.00","currentPrice":"2643.50","oldStopLoss":"2635.00","stopLoss":"2640.32","oldTakeProfit":"2650.00","takeProfit":"2650.00","floatingPnl":"17.50","lockedPnl":"0.05","changeKind":"break_even","source":"ai_agent"}`
	reqSltp := httptest.NewRequest(http.MethodPost, "/internal/trading/notifications/event", bytes.NewBufferString(sltpPayload))
	recSltp := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(recSltp, reqSltp)
	if recSltp.Code != http.StatusOK || !strings.Contains(recSltp.Body.String(), `"sentCount":2`) {
		t.Fatalf("expected 200 with sentCount:2 for sltp_modified, got %d %s", recSltp.Code, recSltp.Body.String())
	}

	closePayload := `{"event":"position_closed","mode":"demo_sim","instrument":"XAUUSD","side":"buy","volume":"0.05","positionId":"sim-pos-1","entryPrice":"2640.00","exitPrice":"2650.00","netPnl":"49.65","balance":"10049.65","source":"tp","closeTrigger":"tp"}`
	reqClose := httptest.NewRequest(http.MethodPost, "/internal/trading/notifications/event", bytes.NewBufferString(closePayload))
	recClose := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(recClose, reqClose)
	if recClose.Code != http.StatusOK || !strings.Contains(recClose.Body.String(), `"sentCount":2`) {
		t.Fatalf("expected 200 with sentCount:2 for position_closed, got %d %s", recClose.Code, recClose.Body.String())
	}

	// Verify messages actually landed in OpenWA fake for both recipients
	for _, chatID := range []string{"6281111111111@c.us", "6282222222222@c.us"} {
		c, b, _, err := h.wired.WASvc.Proxy(context.Background(), http.MethodGet, "/api/sessions/main/messages", "chatId="+chatID, nil, "")
		if err != nil || c != http.StatusOK {
			t.Fatalf("fetch messages for %s failed: code=%d err=%v", chatID, c, err)
		}
		txt := string(b)
		if !strings.Contains(txt, "Open Posisi Buy XAU/USD") ||
			!strings.Contains(txt, "Break Even Buy XAU/USD") ||
			!strings.Contains(txt, "Close Posisi Buy XAU/USD") {
			t.Fatalf("expected open, sltp, and close WhatsApp notifications for %s, got: %s", chatID, txt)
		}
	}

	// 5. Disabling notifyOpen & notifySltp skips open & sltp events (204) while still sending close events
	putCloseOnly := h.do("PUT", "/v1/trading/notifications/config", map[string]any{
		"enabled":     true,
		"waSession":   "main",
		"recipients":  []string{"6281111111111"},
		"notifyOpen":  false,
		"notifyClose": true,
		"notifySltp":  false,
	}, hdr)
	if putCloseOnly.status != http.StatusOK {
		t.Fatalf("PUT close-only failed: %d %s", putCloseOnly.status, string(putCloseOnly.body))
	}
	reqSkip := httptest.NewRequest(http.MethodPost, "/internal/trading/notifications/event", bytes.NewBufferString(openPayload))
	recSkip := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(recSkip, reqSkip)
	if recSkip.Code != http.StatusNoContent {
		t.Fatalf("expected 204 when notifyOpen=false, got %d %s", recSkip.Code, recSkip.Body.String())
	}
	reqSkipSltp := httptest.NewRequest(http.MethodPost, "/internal/trading/notifications/event", bytes.NewBufferString(sltpPayload))
	recSkipSltp := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(recSkipSltp, reqSkipSltp)
	if recSkipSltp.Code != http.StatusNoContent {
		t.Fatalf("expected 204 when notifySltp=false, got %d %s", recSkipSltp.Code, recSkipSltp.Body.String())
	}

	// 6. autopilot_schedule events still deliver when enabled=true even if open/sltp flags are off
	schedStartPayload := `{"event":"autopilot_schedule","mode":"demo_sim","instrument":"BTCUSD","source":"autopilot","changeKind":"started","scheduleWindow":"08:00-22:00 WIB"}`
	reqSchedStart := httptest.NewRequest(http.MethodPost, "/internal/trading/notifications/event", bytes.NewBufferString(schedStartPayload))
	recSchedStart := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(recSchedStart, reqSchedStart)
	if recSchedStart.Code != http.StatusOK || !strings.Contains(recSchedStart.Body.String(), `"sentCount":1`) {
		t.Fatalf("expected 200 with sentCount:1 for autopilot_schedule started, got %d %s", recSchedStart.Code, recSchedStart.Body.String())
	}

	schedStopPayload := `{"event":"autopilot_schedule","mode":"demo_sim","instrument":"BTCUSD","source":"autopilot","changeKind":"stopped","scheduleWindow":"08:00-22:00 WIB"}`
	reqSchedStop := httptest.NewRequest(http.MethodPost, "/internal/trading/notifications/event", bytes.NewBufferString(schedStopPayload))
	recSchedStop := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(recSchedStop, reqSchedStop)
	if recSchedStop.Code != http.StatusOK || !strings.Contains(recSchedStop.Body.String(), `"sentCount":1`) {
		t.Fatalf("expected 200 with sentCount:1 for autopilot_schedule stopped, got %d %s", recSchedStop.Code, recSchedStop.Body.String())
	}

	c, b, _, err := h.wired.WASvc.Proxy(context.Background(), http.MethodGet, "/api/sessions/main/messages", "chatId=6281111111111@c.us", nil, "")
	if err != nil || c != http.StatusOK {
		t.Fatalf("fetch messages for schedule check failed: code=%d err=%v", c, err)
	}
	txt := string(b)
	if !strings.Contains(txt, "AI AUTOPILOT AKTIF (JADWAL)") || !strings.Contains(txt, "AI AUTOPILOT BERHENTI (JADWAL)") {
		t.Fatalf("expected schedule start & stop WhatsApp notifications, got: %s", txt)
	}
}
