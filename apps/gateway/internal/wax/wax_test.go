package wax

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/events"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax/wafake"
)

func setup(t *testing.T) (*Service, *wafake.Server, *events.Hub) {
	t.Helper()
	f := wafake.New()
	t.Cleanup(f.Close)
	st, err := store.Open(context.Background(), t.TempDir()+"/w.db")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	env, _ := crypto.NewEnvelope(make([]byte, 32))
	hub := events.New()
	c := egress.NewPolicy("*").AllowPrivateForTests().Client(5 * time.Second)
	return New(st.DB, env, c, c, hub), f, hub
}

func TestAllowlist(t *testing.T) {
	ok := [][2]string{
		{"GET", "/api/health"}, {"POST", "/api/auth/validate"}, {"GET", "/api/sessions"}, {"POST", "/api/sessions"}, {"GET", "/api/sessions/main/chats"},
		{"POST", "/api/sessions/main/messages"}, {"POST", "/api/sessions/main/chats/6281@c.us/read"}, {"GET", "/api/search"}, {"GET", "/api/media/abc123"},
		{"POST", "/api/sessions/main/groups/120@g.us/participants"}, {"GET", "/api/webhooks/delivery-failures"}, {"POST", "/api/sessions/main/pairing-code"},
	}
	for _, c := range ok {
		if !Allowed(c[0], c[1]) {
			t.Errorf("must allow %v", c)
		}
	}
	bad := [][2]string{
		{"GET", "/"}, {"GET", "/api"}, {"GET", "/api/admin/keys"}, {"GET", "/api/sessions/../admin"}, {"GET", "/api/sessions//x"}, {"POST", "/api/sessions/main/webhooks"},
		{"DELETE", "/api/sessions/main/webhooks/1"}, {"TRACE", "/api/health"}, {"GET", "/api/sessions/main/chats?x"}, {"GET", "/internal/metrics"}, {"GET", "/api/webhooks"},
	}
	for _, c := range bad {
		if Allowed(c[0], c[1]) {
			t.Errorf("must refuse %v", c)
		}
	}
	if !StepUp("POST", "/api/sessions") || !StepUp("DELETE", "/api/sessions/main") || !StepUp("POST", "/api/sessions/main/force-kill") || StepUp("POST", "/api/sessions/main/messages") {
		t.Error("step-up rules wrong")
	}
	if !IsSend("POST", "/api/sessions/main/messages") || IsSend("GET", "/api/sessions/main/messages") || IsSend("POST", "/api/sessions/main/chats/x/read") {
		t.Error("send detection wrong")
	}
}

func TestConnectValidatesAndSealsKey(t *testing.T) {
	s, f, _ := setup(t)
	ctx := context.Background()
	if _, err := s.Connect(ctx, f.URL, "wrong-key", true); !errors.Is(err, ErrRejected) {
		t.Fatalf("bad key must be rejected, got %v", err)
	}
	if _, err := s.Connect(ctx, "ftp://x", wafake.Key, true); !errors.Is(err, ErrBadConfig) {
		t.Fatalf("bad url: %v", err)
	}
	if _, err := s.Connect(ctx, f.URL, wafake.Key, false); !errors.Is(err, ErrBadConfig) {
		t.Fatalf("plain http needs the private flag: %v", err)
	}
	info, err := s.Connect(ctx, f.URL, wafake.Key, true)
	if err != nil || !info.Connected {
		t.Fatalf("connect: %v %+v", err, info)
	}
	var raw []byte
	if err := s.DB.QueryRow(`SELECT enc_key FROM wa_connection`).Scan(&raw); err != nil || strings.Contains(string(raw), wafake.Key) {
		t.Fatalf("api key must be sealed: %v", err)
	}
	code, body, _, err := s.Proxy(ctx, "GET", "/api/sessions", "", nil, "")
	if err != nil || code != 200 || !strings.Contains(string(body), "Studio line") {
		t.Fatalf("proxy: %v %d %s", err, code, body)
	}
	if _, _, _, err := s.Proxy(ctx, "GET", "/api/sessions/main/webhooks", "", nil, ""); !errors.Is(err, ErrNotAllowed) {
		t.Fatalf("webhooks are not proxied: %v", err)
	}
	if err := s.Disconnect(ctx); err != nil {
		t.Fatal(err)
	}
	if _, _, _, err := s.Proxy(ctx, "GET", "/api/sessions", "", nil, ""); !errors.Is(err, ErrNotConnected) {
		t.Fatalf("after disconnect: %v", err)
	}
}

func TestSendRateLimit(t *testing.T) {
	s, f, _ := setup(t)
	ctx := context.Background()
	if _, err := s.Connect(ctx, f.URL, wafake.Key, true); err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	s.Now = func() time.Time { return now }
	for i := 0; i < sendLimit; i++ {
		if _, _, _, err := s.Proxy(ctx, "POST", "/api/sessions/main/messages", "", []byte(`{"chatId":"6281111111111@c.us","text":"x"}`), "application/json"); err != nil {
			t.Fatalf("send %d: %v", i, err)
		}
	}
	if _, _, _, err := s.Proxy(ctx, "POST", "/api/sessions/main/messages", "", []byte(`{}`), "application/json"); !errors.Is(err, ErrRate) {
		t.Fatalf("the 31st message in a minute must be refused: %v", err)
	}
	now = now.Add(61 * time.Second)
	if _, _, _, err := s.Proxy(ctx, "POST", "/api/sessions/main/messages", "", []byte(`{"chatId":"6281111111111@c.us","text":"y"}`), "application/json"); err != nil {
		t.Fatalf("window must reopen: %v", err)
	}
}

func TestWebhookSignatureDedupeAndRealtime(t *testing.T) {
	s, f, hub := setup(t)
	ctx := context.Background()
	if _, err := s.Connect(ctx, f.URL, wafake.Key, true); err != nil {
		t.Fatal(err)
	}
	ch, cancel := hub.Subscribe()
	defer cancel()
	hook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		if err := s.Verify(r.Context(), b, r.Header.Get("X-OpenWA-Signature")); err != nil {
			w.WriteHeader(401)
			return
		}
		if _, err := s.Ingest(r.Context(), b); err != nil {
			w.WriteHeader(400)
			return
		}
		w.WriteHeader(204)
	}))
	defer hook.Close()
	id, tested, err := s.EnsureWebhook(ctx, "main", hook.URL)
	if err != nil || id == "" || !tested {
		t.Fatalf("ensure webhook: %v %q %v", err, id, tested)
	}
	if id2, _, _ := s.EnsureWebhook(ctx, "main", hook.URL); id2 != id {
		t.Fatalf("webhook must be registered once: %q vs %q", id2, id)
	}
	n, _ := f.Webhooks()
	if n != 1 {
		t.Fatalf("webhooks at openwa = %d", n)
	}
	f.Incoming("main", "6281111111111@c.us", "Dewi", "hello there")
	for got := false; !got; {
		select {
		case e := <-ch:
			got = e.Type == "wa" && strings.Contains(string(e.Data), "hello there") // the webhook test event arrives first
		case <-time.After(2 * time.Second):
			t.Fatal("message not pushed")
		}
	}
	// A replay of the same event is ignored; a forged one is rejected.
	body := []byte(`{"id":"dup-1","event":"message.received","session":"main","data":{"body":"x"}}`)
	if ok, err := s.Ingest(ctx, body); !ok || err != nil {
		t.Fatalf("first: %v %v", ok, err)
	}
	if ok, _ := s.Ingest(ctx, body); ok {
		t.Fatal("duplicate must be dropped")
	}
	if err := s.Verify(ctx, body, "sha256=00"); !errors.Is(err, ErrSignature) {
		t.Fatalf("forged signature accepted: %v", err)
	}
	m := hmac.New(sha256.New, []byte("wrong-secret"))
	m.Write(body)
	if err := s.Verify(ctx, body, hex.EncodeToString(m.Sum(nil))); !errors.Is(err, ErrSignature) {
		t.Fatalf("wrong secret accepted: %v", err)
	}
	// Session status changes are remembered for the status page.
	f.Event("main", "session.disconnected", map[string]any{})
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) && s.Statuses()["main"] != "disconnected" {
		time.Sleep(10 * time.Millisecond)
	}
	if s.Statuses()["main"] != "disconnected" {
		t.Fatalf("status not tracked: %v", s.Statuses())
	}
}
