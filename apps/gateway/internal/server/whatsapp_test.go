package server

import (
	"strings"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax/wafake"
)

func TestWhatsAppConnectionAndSession(t *testing.T) {
	h := newHarness(t)
	access := h.onboard()
	fake := wafake.New()
	t.Cleanup(fake.Close)
	hdr := bearer(access)

	if r := h.do("GET", "/v1/wa/connection", nil, nil); r.status != 401 {
		t.Fatalf("needs a session: %d", r.status)
	}
	if r := h.do("GET", "/v1/wa/sessions", nil, hdr); r.status != 409 {
		t.Fatalf("not connected yet: %d", r.status)
	}
	in := map[string]any{"url": fake.URL, "apiKey": wafake.Key, "allowPrivate": true}
	if r := h.do("PUT", "/v1/wa/connection", map[string]any{"url": fake.URL, "apiKey": "nope-nope", "allowPrivate": true}, hdr); r.status != 400 {
		t.Fatalf("bad key: %d %s", r.status, r.body)
	}
	c := h.do("PUT", "/v1/wa/connection", in, hdr)
	if c.status != 200 || strings.Contains(string(c.body), wafake.Key) {
		t.Fatalf("connect: %d %s", c.status, c.body)
	}

	if r := h.do("POST", "/v1/wa/connection/test", map[string]any{}, hdr); r.status != 200 || !strings.Contains(string(r.body), "0.10.6") {
		t.Fatalf("test the stored connection: %d %s", r.status, r.body)
	}

	if r := h.do("GET", "/v1/wa/sessions", nil, hdr); r.status != 200 || !strings.Contains(string(r.body), "Studio line") {
		t.Fatalf("sessions: %d %s", r.status, r.body)
	}
	if r := h.do("PUT", "/v1/wa/session", map[string]any{"session": "lain"}, hdr); r.status != 400 || code(r) != "whatsapp_session_unknown" {
		t.Fatalf("unknown session: %d %s", r.status, r.body)
	}
	if r := h.do("PUT", "/v1/wa/session", map[string]any{"session": "main"}, hdr); r.status != 200 || r.json(t)["session"] != "main" {
		t.Fatalf("choose: %d %s", r.status, r.body)
	}
	// The browser has no way through to OpenWA itself.
	for _, p := range []string{"/v1/wa/api/sessions", "/v1/wa/api/sessions/main/chats", "/v1/wa/api/sessions/main/messages"} {
		if r := h.do("GET", p, nil, hdr); r.status != 404 {
			t.Fatalf("%s must not exist: %d", p, r.status)
		}
	}

	// Disconnecting removes the connection and the sealed key.
	if r := h.do("DELETE", "/v1/wa/connection", nil, hdr); r.status != 204 {
		t.Fatalf("disconnect: %d", r.status)
	}
	if info := h.do("GET", "/v1/wa/connection", nil, hdr).json(t); info["connected"] != false {
		t.Fatalf("still connected: %v", info)
	}
}
