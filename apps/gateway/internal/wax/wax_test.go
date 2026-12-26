package wax

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/pgtest"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax/wafake"
)

func setup(t *testing.T) (*Service, *wafake.Server) {
	t.Helper()
	f := wafake.New()
	t.Cleanup(f.Close)
	st, err := store.Open(context.Background(), pgtest.URL(t))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	env, _ := crypto.NewEnvelope(make([]byte, 32))
	c := egress.NewPolicy("*").AllowPrivateForTests().Client(5 * time.Second)
	return New(st.DB, env, c, c), f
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
	if !ChangesSession("POST", "/api/sessions") || !ChangesSession("DELETE", "/api/sessions/main") || !ChangesSession("POST", "/api/sessions/main/force-kill") || ChangesSession("POST", "/api/sessions/main/messages") {
		t.Error("session change rules wrong")
	}
	if !IsSend("POST", "/api/sessions/main/messages") || IsSend("GET", "/api/sessions/main/messages") || IsSend("POST", "/api/sessions/main/chats/x/read") {
		t.Error("send detection wrong")
	}
}

func TestConnectValidatesAndSealsKey(t *testing.T) {
	s, f := setup(t)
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
	s, f := setup(t)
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
