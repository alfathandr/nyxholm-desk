package server

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/http/httputil"
	"net/url"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax/wafake"
)

const (
	waChatA    = "6289911112222@c.us" // Tim A, hanya akun A
	waChatB    = "6287733334444@c.us" // Tim B, hanya akun B
	waChatFail = "6281155556666@c.us" // Tim A cadangan, OpenWA menolak dan menyebut chatId di pesan galat
)

// waFailingProxy sits in front of wafake and rejects sends to waChatFail with an error that quotes the chat id.
func waFailingProxy(t *testing.T, upstream string) *httptest.Server {
	t.Helper()
	u, _ := url.Parse(upstream)
	rp := httputil.NewSingleHostReverseProxy(u)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost && strings.Contains(r.URL.Path, "/messages") {
			b, _ := io.ReadAll(r.Body)
			r.Body = io.NopCloser(bytes.NewReader(b))
			r.ContentLength = int64(len(b))
			if strings.Contains(string(b), waChatFail) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusUnprocessableEntity)
				_, _ = w.Write([]byte(`{"message":"chat ` + waChatFail + ` tidak terdaftar di WhatsApp"}`))
				return
			}
		}
		rp.ServeHTTP(w, r)
	}))
	t.Cleanup(srv.Close)
	return srv
}

// composerEcho rewrites the deterministic draft line by line and keeps every number (adaptive composer).
type composerEcho struct {
	mu    sync.Mutex
	calls int
	drop  bool // drop the numbers: the validator must reject this rewrite
}

func (c *composerEcho) Invoke(_ context.Context, role string, req tradingx.AIRouterRequest) (tradingx.AIRouterResult, error) {
	c.mu.Lock()
	c.calls++
	c.mu.Unlock()
	var in struct {
		Draft string `json:"deterministicDraft"`
	}
	_ = json.Unmarshal([]byte(req.UserPayload), &in)
	lines := strings.Split(in.Draft, "\n")
	out := []string{"✅ *Desk: posisi ditutup*"}
	for _, l := range lines[1:] {
		l = strings.TrimSpace(strings.Map(func(r rune) rune {
			if r >= 0x1F000 && r <= 0x1FAFF || r >= 0x2600 && r <= 0x27BF { // satu simbol status saja
				return -1
			}
			return r
		}, strings.TrimPrefix(l, "•")))
		if l != "" {
			out = append(out, l)
		}
	}
	text := strings.Join(out, "\n")
	if c.drop {
		text = "✅ Posisi ditutup dengan profit."
	}
	return tradingx.AIRouterResult{AIRouterRuntimeResult: tradingx.AIRouterRuntimeResult{Content: text, ModelName: "fake-composer"}}, nil
}

func TestTradingWARecipientsPerAccountRoutingMaskingAndComposer(t *testing.T) {
	sink := &lockedBuffer{}
	testLogSink = sink
	t.Cleanup(func() { testLogSink = nil })

	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)

	waFake := wafake.New()
	defer waFake.Close()
	waProxy := waFailingProxy(t, waFake.URL)
	if _, err := h.wired.WASvc.Connect(context.Background(), waProxy.URL, wafake.Key, true); err != nil {
		t.Fatal(err)
	}
	accA, err := h.feat.ExnessAcct.Create(t.Context(), exnessInput("Akun A"))
	if err != nil {
		t.Fatal(err)
	}
	inB := exnessInput("Akun B")
	inB.AccountID = "987654321"
	accB, err := h.feat.ExnessAcct.Create(t.Context(), inB)
	if err != nil {
		t.Fatal(err)
	}
	inC := exnessInput("Akun C")
	inC.AccountID = "555444333"
	accC, err := h.feat.ExnessAcct.Create(t.Context(), inC)
	if err != nil {
		t.Fatal(err)
	}

	add := func(label, number, acc string) {
		t.Helper()
		res := h.do("POST", "/v1/trading/notifications/recipients", map[string]any{
			"label": label, "number": number, "accountScope": "selected", "accountIds": []string{acc}, "categories": []string{"execution"},
		}, hdr)
		if res.status != http.StatusCreated {
			t.Fatalf("recipient %s: %d %s", label, res.status, res.body)
		}
	}
	add("Tim A", "0899-1111-2222", accA.ID)
	add("Tim B", "+62 877 3333 4444", accB.ID)
	if res := h.do("PUT", "/v1/trading/notifications/config", map[string]any{
		"enabled": true, "waSession": "main", "recipients": []string{}, "notifyOpen": true, "notifyClose": true, "notifySltp": true,
	}, hdr); res.status != http.StatusOK {
		t.Fatalf("config: %d %s", res.status, res.body)
	}

	sent := func(chat string) []string { return waFake.Sent("main", chat) }
	closeEv := func(acc string) string {
		return `{"event":"position_closed","mode":"real","instrument":"XAUUSD","side":"sell","volume":"0.05","netPnl":"5.25","currency":"USD","positionId":"pos-77","accountId":"` + acc + `"}`
	}

	// 1. Event akun A hanya ke penerima akun A.
	code, body, idA := fireDesk(h, closeEv(accA.ID))
	if code != http.StatusOK || !strings.Contains(body, `"sentCount":1`) {
		t.Fatalf("akun A: %d %s", code, body)
	}
	if len(sent(waChatA)) != 1 || len(sent(waChatB)) != 0 {
		t.Fatalf("akun A: A=%d B=%d", len(sent(waChatA)), len(sent(waChatB)))
	}
	// 2. Event akun B hanya ke penerima akun B.
	if code, body, _ = fireDesk(h, closeEv(accB.ID)); code != http.StatusOK || !strings.Contains(body, `"sentCount":1`) {
		t.Fatalf("akun B: %d %s", code, body)
	}
	if len(sent(waChatA)) != 1 || len(sent(waChatB)) != 1 {
		t.Fatalf("akun B: A=%d B=%d", len(sent(waChatA)), len(sent(waChatB)))
	}
	// Pesan memuat angka spesifik dan akun yang benar.
	msgA, msgB := sent(waChatA)[0], sent(waChatB)[0]
	for _, want := range []string{"0.05", "5.25", "Akun A", "WIB"} {
		if !strings.Contains(msgA, want) {
			t.Fatalf("pesan akun A tanpa %q: %s", want, msgA)
		}
	}
	if !strings.Contains(msgB, "Akun B") || strings.Contains(msgB, "Akun A") {
		t.Fatalf("pesan akun B salah akun: %s", msgB)
	}

	// 3. Akun tanpa penerima: tidak ada pengiriman sama sekali, event tetap tercatat.
	before := len(sent(waChatA)) + len(sent(waChatB))
	code, _, idC := fireDesk(h, closeEv(accC.ID))
	if code != http.StatusNoContent {
		t.Fatalf("akun C: %d", code)
	}
	evC, _ := tradingx.GetDeskEvent(context.Background(), h.st.DB, idC)
	if evC.WADeliveryStatus != tradingx.DeliveryNotApplicable || !strings.Contains(string(evC.WADeliveryDetail), "no_recipients") || evC.AccountID != accC.ID {
		t.Fatalf("akun C: %+v %s", evC, evC.WADeliveryDetail)
	}
	// Kategori yang tidak dilanggan siapa pun (ratchet) juga tidak terkirim.
	if code, _, _ = fireDesk(h, `{"event":"sltp_modified","instrument":"XAUUSD","side":"buy","changeKind":"break_even","accountId":"`+accA.ID+`"}`); code != http.StatusNoContent {
		t.Fatalf("ratchet tanpa pelanggan: %d", code)
	}
	if after := len(sent(waChatA)) + len(sent(waChatB)); after != before {
		t.Fatalf("pesan terkirim tanpa penerima: %d -> %d", before, after)
	}

	// 4. Nomor gagal: galat OpenWA menyebut chatId, tetapi API dan log hanya memuat nomor tersamar.
	add("Tim A cadangan", "0811-5555-6666", accA.ID)
	code, body, idFail := fireDesk(h, closeEv(accA.ID))
	if code != http.StatusOK || !strings.Contains(body, `"sentCount":1`) || !strings.Contains(body, `"failedCount":1`) {
		t.Fatalf("partial: %d %s", code, body)
	}
	evFail := waitDelivery(t, h, idFail, tradingx.DeliveryPartial)
	if !strings.Contains(string(evFail.WADeliveryDetail), "+62 811-••••-6666") {
		t.Fatalf("detail tanpa nomor tersamar: %s", evFail.WADeliveryDetail)
	}

	// 5. Komposer adaptif: tulisan ulang LLM dipakai bila semua angka tetap ada, ditolak bila angka hilang.
	echo := &composerEcho{}
	p := h.feat.deskPipeline()
	p.composer.LLM = echo
	if res := h.do("PUT", "/v1/trading/events/settings", map[string]any{"composerEnabled": true}, hdr); res.status != http.StatusOK {
		t.Fatalf("settings: %d", res.status)
	}
	_, _, idLLM := fireDesk(h, closeEv(accB.ID))
	evLLM := waitDelivery(t, h, idLLM, tradingx.DeliverySent)
	msgs := sent(waChatB)
	last := msgs[len(msgs)-1]
	if evLLM.Composer != "llm:fake-composer" || !strings.HasPrefix(last, "✅ *Desk: posisi ditutup*") {
		t.Fatalf("komposer: %q pesan %q", evLLM.Composer, last)
	}
	for _, want := range []string{"0.05", "5.25", "Akun B"} {
		if !strings.Contains(last, want) {
			t.Fatalf("pesan komposer tanpa %q: %s", want, last)
		}
	}
	echo.drop = true
	_, _, idDrop := fireDesk(h, closeEv(accB.ID))
	evDrop := waitDelivery(t, h, idDrop, tradingx.DeliverySent)
	msgs = sent(waChatB)
	if evDrop.Composer != "deterministic" || !strings.Contains(string(evDrop.WADeliveryDetail), "missing number") || !strings.Contains(msgs[len(msgs)-1], "5.25") {
		t.Fatalf("validasi komposer: %q %s %s", evDrop.Composer, evDrop.WADeliveryDetail, msgs[len(msgs)-1])
	}

	// 6. Tidak ada nomor utuh di API penerima, API event, maupun log.
	raw := []string{"6289911112222", "6287733334444", "6281155556666", "089911112222", "081155556666"}
	check := func(where, s string) {
		t.Helper()
		for _, n := range raw {
			if strings.Contains(s, n) {
				t.Fatalf("%s memuat nomor utuh %s:\n%s", where, n, s)
			}
		}
	}
	rec := h.do("GET", "/v1/trading/notifications/recipients", nil, hdr)
	if !strings.Contains(string(rec.body), "+62 899-••••-2222") {
		t.Fatalf("daftar penerima: %s", rec.body)
	}
	check("API penerima", string(rec.body))
	evs := h.do("GET", "/v1/trading/events?limit=50", nil, hdr)
	if evs.status != http.StatusOK || !strings.Contains(string(evs.body), idA) {
		t.Fatalf("API event: %d %s", evs.status, evs.body)
	}
	check("API event", string(evs.body))
	time.Sleep(50 * time.Millisecond)
	if !strings.Contains(sink.String(), "partial/full failure") {
		t.Fatalf("log kegagalan WA tidak tercatat: %s", sink.String())
	}
	check("log gateway", sink.String())
}

// TestDeskEventFreeTextSecretsAreMasked sends an engine event whose free text quotes secrets, a phone, a session
// JWT and an MCP token: WhatsApp text, desk event API and logs must carry only masked values.
func TestDeskEventFreeTextSecretsAreMasked(t *testing.T) {
	sink := &lockedBuffer{}
	testLogSink = sink
	t.Cleanup(func() { testLogSink = nil })
	h, hdr, p := deskSetup(t)
	var got []string
	p.send = func(_ context.Context, _ string, _ []string, text string) tradingNotificationTestResponse {
		got = append(got, text)
		return tradingNotificationTestResponse{SentCount: 1, Results: []tradingNotificationDeliveryResult{{OK: true}}}
	}
	jwt := "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJvd25lciJ9.c2lnbmF0dXJlLXBhbHN1"
	mcp := "nyx_mcp_" + strings.Repeat("Q", 40)
	payload, _ := json.Marshal(map[string]any{
		"event": "order_rejected", "severity": "warning", "instrument": "XAUUSD",
		"reason":    "Broker menolak. Hubungi 081234567890 atau 6289911112222@c.us. Sesi " + jwt + ". Token " + mcp + ". Authorization: Bearer abcdefgh12345678",
		"apiKey":    "EXN-RAW-KEY-123",
		"apiSecret": "EXN-RAW-SECRET-456",
	})
	code, _, id := fireDesk(h, string(payload))
	if code != http.StatusOK {
		t.Fatalf("code %d", code)
	}
	waitDelivery(t, h, id, tradingx.DeliverySent)
	evs := h.do("GET", "/v1/trading/events?limit=10", nil, hdr)
	all := strings.Join(got, "\n") + "\n" + string(evs.body) + "\n" + sink.String()
	for _, bad := range []string{"081234567890", "6281234567890", "6289911112222", jwt, mcp, "abcdefgh12345678", "EXN-RAW-KEY-123", "EXN-RAW-SECRET-456"} {
		if strings.Contains(all, bad) {
			t.Fatalf("bocor %q:\nWA=%v\nAPI=%s", bad, got, evs.body)
		}
	}
	if len(got) != 1 || !strings.Contains(got[0], "+62 812-••••-7890") {
		t.Fatalf("WA tanpa nomor tersamar: %v", got)
	}
}
