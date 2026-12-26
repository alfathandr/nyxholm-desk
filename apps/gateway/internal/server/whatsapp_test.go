package server

import (
	"strings"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax/wafake"
)

func TestWhatsAppConnectionAndProxy(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	fake := wafake.New()
	t.Cleanup(fake.Close)
	hdr := bearer(access)

	if r := h.do("GET", "/v1/wa/connection", nil, nil); r.status != 401 {
		t.Fatalf("needs a session: %d", r.status)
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
