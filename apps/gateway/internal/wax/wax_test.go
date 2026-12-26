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
	if v, err := s.Test(ctx, "", "", false); err != nil || v != "0.10.6" {
		t.Fatalf("an empty key tests the stored connection: %v %q", err, v)
	}
	if _, err := s.Connect(ctx, f.URL, "", true); !errors.Is(err, ErrBadConfig) {
		t.Fatalf("a connection needs a key: %v", err)
	}
	if err := s.Disconnect(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Sessions(ctx); !errors.Is(err, ErrNotConnected) {
		t.Fatalf("after disconnect: %v", err)
	}
	if _, err := s.Test(ctx, "", "", false); !errors.Is(err, ErrNotConnected) {
		t.Fatalf("nothing stored to test: %v", err)
	}
}

func TestSessionThatSends(t *testing.T) {
	s, f := setup(t)
	ctx := context.Background()
	if err := s.SendText(ctx, "6281111111111", "x"); !errors.Is(err, ErrNotConnected) {
		t.Fatalf("not connected: %v", err)
	}
	info, err := s.Connect(ctx, f.URL, wafake.Key, true)
	if err != nil || info.Ready() {
		t.Fatalf("no session is chosen yet: %v %+v", err, info)
	}
	if err := s.SendText(ctx, "6281111111111", "x"); !errors.Is(err, ErrNoSession) {
		t.Fatalf("no session: %v", err)
	}
	list, err := s.Sessions(ctx)
	if err != nil || len(list) != 1 || list[0] != (Session{ID: "main", Name: "Studio line", Phone: "6281234567890", Status: "connected"}) {
		t.Fatalf("sessions: %v %+v", err, list)
	}
	if _, err := s.UseSession(ctx, "lain"); !errors.Is(err, ErrNoSession) {
		t.Fatalf("unknown session: %v", err)
	}
	if info, err = s.UseSession(ctx, "main"); err != nil || !info.Ready() {
		t.Fatalf("choose: %v %+v", err, info)
	}
	if err := s.SendText(ctx, "6281111111111", "Siap"); err != nil {
		t.Fatal(err)
	}
	if got := f.Sent("main", "6281111111111@c.us"); len(got) != 1 || got[0] != "Siap" {
		t.Fatalf("sent: %v", got)
	}
	// The same address keeps the session, another OpenWA has other sessions.
	if info, err = s.Connect(ctx, f.URL, wafake.Key, true); err != nil || info.Session != "main" {
		t.Fatalf("new key: %v %+v", err, info)
	}
	other := wafake.New()
	t.Cleanup(other.Close)
	if info, err = s.Connect(ctx, other.URL, wafake.Key, true); err != nil || info.Session != "" {
		t.Fatalf("new address: %v %+v", err, info)
	}
}

func TestSendRateLimit(t *testing.T) {
	s, f := setup(t)
	ctx := context.Background()
	if _, err := s.Connect(ctx, f.URL, wafake.Key, true); err != nil {
		t.Fatal(err)
	}
	if _, err := s.UseSession(ctx, "main"); err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	s.Now = func() time.Time { return now }
	for i := 0; i < sendLimit; i++ {
		if err := s.SendText(ctx, "6281111111111", "x"); err != nil {
			t.Fatalf("send %d: %v", i, err)
		}
	}
	if err := s.SendText(ctx, "6281111111111", "x"); !errors.Is(err, ErrRate) {
		t.Fatalf("the 31st message in a minute must be refused: %v", err)
	}
	now = now.Add(61 * time.Second)
	if err := s.SendText(ctx, "6281111111111", "y"); err != nil {
		t.Fatalf("window must reopen: %v", err)
	}
}
