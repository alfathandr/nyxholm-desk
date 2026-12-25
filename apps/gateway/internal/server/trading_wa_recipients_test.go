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

func TestTradingWARecipientsCRUDAndRouting(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)

	waFake := wafake.New()
	defer waFake.Close()
	if _, err := h.wired.WASvc.Connect(context.Background(), waFake.URL, wafake.Key, true); err != nil {
		t.Fatal(err)
	}
	accA, err := h.feat.ExnessAcct.Create(t.Context(), exnessInput("Akun A"))
	if err != nil {
		t.Fatal(err)
	}
	in2 := exnessInput("Akun B")
	in2.AccountID = "987654321"
	accB, err := h.feat.ExnessAcct.Create(t.Context(), in2)
	if err != nil {
		t.Fatal(err)
	}

	type view struct {
		ID           string   `json:"id"`
		Label        string   `json:"label"`
		NumberMasked string   `json:"numberMasked"`
		Enabled      bool     `json:"enabled"`
		AccountScope string   `json:"accountScope"`
		AccountIDs   []string `json:"accountIds"`
	}
	create := func(body map[string]any) (view, int, string) {
		res := h.do("POST", "/v1/trading/notifications/recipients", body, hdr)
		var v view
		_ = json.Unmarshal(res.body, &v)
		return v, res.status, string(res.body)
	}

	all, code, raw := create(map[string]any{"label": "Owner", "number": "0812-3456-7890", "accountScope": "all", "categories": []string{"execution", "system_health"}})
	if code != http.StatusCreated || all.NumberMasked != "+62 812-••••-7890" || strings.Contains(raw, "6281234567890") {
		t.Fatalf("create all: %d %s", code, raw)
	}
	selA, code, raw := create(map[string]any{"label": "Tim A", "number": "+62 899 1111 2222", "accountScope": "selected", "accountIds": []string{accA.ID}, "categories": []string{"execution"}})
	if code != http.StatusCreated {
		t.Fatalf("create selected: %d %s", code, raw)
	}
	if _, code, _ = create(map[string]any{"number": "0812-3456-7890", "categories": []string{"execution"}}); code != http.StatusBadRequest {
		t.Fatalf("duplicate must be 400, got %d", code)
	}
	if _, code, _ = create(map[string]any{"number": "081200000001", "accountScope": "selected", "accountIds": []string{"nope"}}); code != http.StatusBadRequest {
		t.Fatalf("unknown account must be 400, got %d", code)
	}

	if res := h.do("PUT", "/v1/trading/notifications/config", map[string]any{
		"enabled": true, "waSession": "main", "recipients": []string{}, "notifyOpen": true, "notifyClose": true, "notifySltp": true,
	}, hdr); res.status != http.StatusOK {
		t.Fatalf("enable global: %d %s", res.status, string(res.body))
	}

	fire := func(payload string) (int, string) {
		req := httptest.NewRequest(http.MethodPost, "/internal/trading/notifications/event", bytes.NewBufferString(payload))
		rec := httptest.NewRecorder()
		h.wired.TradingEgressProxy.ServeHTTP(rec, req)
		return rec.Code, rec.Body.String()
	}
	closeEv := func(acc string) string {
		return `{"event":"position_closed","mode":"real","instrument":"XAUUSD","side":"sell","volume":"0.05","netPnl":"5.00","currency":"USD","accountId":"` + acc + `"}`
	}
	if c, b := fire(closeEv(accA.ID)); c != http.StatusOK || !strings.Contains(b, `"sentCount":2`) || strings.Contains(b, "6281234567890") {
		t.Fatalf("account A close: %d %s", c, b)
	}
	if c, b := fire(closeEv(accB.ID)); c != http.StatusOK || !strings.Contains(b, `"sentCount":1`) {
		t.Fatalf("account B close: %d %s", c, b)
	}
	// Category filter: ratchet not subscribed by anyone.
	if c, _ := fire(`{"event":"sltp_modified","instrument":"XAUUSD","side":"buy","changeKind":"break_even","accountId":"` + accA.ID + `"}`); c != http.StatusNoContent {
		t.Fatalf("ratchet must be 204, got %d", c)
	}
	// System health goes to Owner only; INFO is dropped.
	if c, b := fire(`{"event":"feed_stale","severity":"warning","instrument":"XAUUSD","reason":"45 detik","accountId":"` + accA.ID + `"}`); c != http.StatusOK || !strings.Contains(b, `"sentCount":1`) {
		t.Fatalf("feed_stale: %d %s", c, b)
	}
	if c, _ := fire(`{"event":"feed_stale","severity":"info"}`); c != http.StatusNoContent {
		t.Fatalf("info must be dropped, got %d", c)
	}
	if c, _ := fire(`{"event":"bogus"}`); c != http.StatusBadRequest {
		t.Fatalf("unknown event must be 400, got %d", c)
	}

	// Toggle off Owner: account B event now reaches nobody.
	if res := h.do("POST", "/v1/trading/notifications/recipients/"+all.ID+"/enabled", map[string]any{"enabled": false}, hdr); res.status != http.StatusOK {
		t.Fatalf("toggle: %d %s", res.status, string(res.body))
	}
	if c, _ := fire(closeEv(accB.ID)); c != http.StatusNoContent {
		t.Fatalf("expected 204 after disabling, got %d", c)
	}

	// Update + test + preview + delete.
	if res := h.do("PUT", "/v1/trading/notifications/recipients/"+selA.ID, map[string]any{"label": "Tim A+B", "accountScope": "selected", "accountIds": []string{accA.ID, accB.ID}, "categories": []string{"execution"}}, hdr); res.status != http.StatusOK || !strings.Contains(string(res.body), accB.ID) {
		t.Fatalf("update: %d %s", res.status, string(res.body))
	}
	res := h.do("POST", "/v1/trading/notifications/recipients/"+selA.ID+"/test", nil, hdr)
	if res.status != http.StatusOK || !strings.Contains(string(res.body), `"sentCount":1`) || strings.Contains(string(res.body), "6289911112222") {
		t.Fatalf("test send: %d %s", res.status, string(res.body))
	}
	_, b, _, _ := h.wired.WASvc.Proxy(context.Background(), http.MethodGet, "/api/sessions/main/messages", "chatId=6289911112222@c.us", nil, "")
	if !strings.Contains(string(b), "Tim A+B") || !strings.Contains(string(b), "Akun A") {
		t.Fatalf("test message missing label/scope: %s", string(b))
	}
	if res := h.do("GET", "/v1/trading/notifications/preview?category=daily_report", nil, hdr); res.status != http.StatusOK || !strings.Contains(string(res.body), "JURNAL HARIAN") {
		t.Fatalf("preview: %d %s", res.status, string(res.body))
	}
	if res := h.do("GET", "/v1/trading/notifications/preview?category=x", nil, hdr); res.status != http.StatusBadRequest {
		t.Fatalf("preview bad category: %d", res.status)
	}
	if res := h.do("DELETE", "/v1/trading/notifications/recipients/"+selA.ID, nil, hdr); res.status != http.StatusOK {
		t.Fatalf("delete: %d", res.status)
	}
	if res := h.do("DELETE", "/v1/trading/notifications/recipients/"+selA.ID, nil, hdr); res.status != http.StatusNotFound {
		t.Fatalf("delete again: %d", res.status)
	}
	if res := h.do("GET", "/v1/trading/notifications/recipients", nil, hdr); strings.Contains(string(res.body), "Tim A") {
		t.Fatalf("deleted recipient still listed: %s", string(res.body))
	}
}
