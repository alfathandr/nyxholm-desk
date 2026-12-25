package server

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax/wafake"
)

func TestWhatsAppConnectionProxyWebhookAndEvents(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	fake := wafake.New()
	t.Cleanup(fake.Close)
	hdr := bearer(access)

	for _, p := range []string{"/v1/wa/connection", "/v1/events/stream"} {
		if r := h.do("GET", p, nil, nil); r.status != 401 {
			t.Fatalf("%s needs a session: %d", p, r.status)
		}
	}
	if r := h.do("GET", "/v1/wa/api/sessions", nil, hdr); r.status != 409 {
		t.Fatalf("not connected yet: %d", r.status)
	}
	in := map[string]any{"url": fake.URL, "apiKey": wafake.Key, "allowPrivate": true}
	if r := h.do("PUT", "/v1/wa/connection", in, hdr); r.status != 403 {
		t.Fatalf("connecting needs step-up: %d", r.status)
	}
	su := bearer(access)
	su["X-StepUp"] = h.stepUp(va, access)
	if r := h.do("PUT", "/v1/wa/connection", map[string]any{"url": fake.URL, "apiKey": "nope-nope", "allowPrivate": true}, su); r.status != 400 {
		t.Fatalf("bad key: %d %s", r.status, r.body)
	}
	su["X-StepUp"] = h.stepUp(va, access)
	c := h.do("PUT", "/v1/wa/connection", in, su)
	if c.status != 200 || strings.Contains(string(c.body), wafake.Key) {
		t.Fatalf("connect: %d %s", c.status, c.body)
	}

	// Proxy: allowed reads/sends work, webhook management and unknown paths do not.
	if r := h.do("GET", "/v1/wa/api/sessions/main/chats", nil, hdr); r.status != 200 || !strings.Contains(string(r.body), "Dewi") {
		t.Fatalf("chats: %d %s", r.status, r.body)
	}
	if r := h.do("POST", "/v1/wa/api/sessions/main/messages", map[string]any{"chatId": "6281111111111@c.us", "text": "Siap!"}, hdr); r.status != 201 {
		t.Fatalf("send: %d %s", r.status, r.body)
	}
	if got := fake.Sent("main", "6281111111111@c.us"); len(got) != 1 || got[0] != "Siap!" {
		t.Fatalf("sent: %v", got)
	}
	for _, p := range []string{"/v1/wa/api/sessions/main/webhooks", "/v1/wa/api/admin", "/v1/wa/api/sessions/../x"} {
		if r := h.do("GET", p, nil, hdr); r.status != 403 && r.status != 404 && r.status != 400 {
			t.Fatalf("%s must be refused: %d", p, r.status)
		}
	}
	// Dangerous session operations need step-up.
	if r := h.do("POST", "/v1/wa/api/sessions/main/force-kill", map[string]any{}, hdr); r.status != 403 {
		t.Fatalf("force-kill needs step-up: %d", r.status)
	}

	// Webhook: registered by the gateway, HMAC verified, pushed over SSE.
	wh := h.do("POST", "/v1/wa/main/webhook", map[string]any{}, hdr)
	if wh.status != 200 || wh.json(t)["tested"] != true {
		t.Fatalf("webhook: %d %s", wh.status, wh.body)
	}
	body := []byte(`{"id":"e1","event":"message.received","session":"main","data":{"body":"hi"}}`)
	if r := h.do("POST", "/hooks/wa", nil, map[string]string{"X-OpenWA-Signature": "sha256=00"}); r.status != 401 {
		t.Fatalf("unsigned hook: %d", r.status)
	}
	sig := func(secretHex string) string {
		m := hmac.New(sha256.New, []byte(secretHex))
		m.Write(body)
		return "sha256=" + hex.EncodeToString(m.Sum(nil))
	}
	secret := func() string {
		var enc []byte
		if err := h.feat.St.DB.QueryRow(`SELECT enc_secret FROM wa_connection`).Scan(&enc); err != nil {
			t.Fatal(err)
		}
		b, err := h.feat.WA.Env.Open(enc, []byte("wa:secret"))
		if err != nil {
			t.Fatal(err)
		}
		return string(b)
	}
	req := func(sg string) int {
		r, _ := http.NewRequest("POST", h.srv.URL+"/hooks/wa", bytes.NewReader(body))
		r.Header.Set("X-OpenWA-Signature", sg)
		resp, err := http.DefaultClient.Do(r)
		if err != nil {
			t.Fatal(err)
		}
		_ = resp.Body.Close()
		return resp.StatusCode
	}
	ch, cancel := h.feat.Hub.Subscribe()
	defer cancel()
	if got := req(sig("wrong")); got != 401 {
		t.Fatalf("wrong secret: %d", got)
	}
	if got := req(sig(secret())); got != 204 {
		t.Fatalf("signed hook: %d", got)
	}
	select {
	case e := <-ch:
		if !strings.Contains(string(e.Data), `"hi"`) {
			t.Fatalf("event: %s", e.Data)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("event not pushed")
	}
	if got := req(sig(secret())); got != 204 { // replay is acknowledged but not pushed again
		t.Fatalf("replay: %d", got)
	}
	select {
	case e := <-ch:
		t.Fatalf("replayed event pushed again: %s", e.Data)
	case <-time.After(200 * time.Millisecond):
	}

	// Disconnect (step-up) removes the connection and the sealed key.
	if r := h.do("DELETE", "/v1/wa/connection", nil, hdr); r.status != 403 {
		t.Fatalf("disconnect needs step-up: %d", r.status)
	}
	su["X-StepUp"] = h.stepUp(va, access)
	if r := h.do("DELETE", "/v1/wa/connection", nil, su); r.status != 204 {
		t.Fatalf("disconnect: %d", r.status)
	}
	if info := h.do("GET", "/v1/wa/connection", nil, hdr).json(t); info["connected"] != false {
		t.Fatalf("still connected: %v", info)
	}
}
