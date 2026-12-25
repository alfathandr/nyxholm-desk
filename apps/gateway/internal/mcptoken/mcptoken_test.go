package mcptoken

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

func newSvc(t *testing.T) *Service {
	t.Helper()
	st, err := store.Open(context.Background(), t.TempDir()+"/g.db")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	return New(st.DB)
}

func TestCreateShowsPlaintextOnceAndStoresHashOnly(t *testing.T) {
	ctx := context.Background()
	s := newSvc(t)
	tok, plain, err := s.Create(ctx, "Claude Desktop", ScopeReadOnly)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.HasPrefix(plain, "nyx_mcp_") || len(plain) != len("nyx_mcp_")+40 {
		t.Fatalf("bad token %q", plain)
	}
	if tok.Prefix != plain[:8] {
		t.Fatalf("prefix %q", tok.Prefix)
	}
	var stored string
	if err := s.DB.QueryRow(`SELECT token_hash FROM mcp_tokens WHERE id=?`, tok.ID).Scan(&stored); err != nil {
		t.Fatal(err)
	}
	if stored != Hash(plain) || strings.Contains(stored, plain[8:]) {
		t.Fatal("hash not stored correctly")
	}
	var n int
	if err := s.DB.QueryRow(`SELECT COUNT(*) FROM mcp_tokens WHERE name LIKE ? OR prefix LIKE ? OR token_hash LIKE ?`, "%"+plain[8:]+"%", "%"+plain[8:]+"%", "%"+plain[8:]+"%").Scan(&n); err != nil || n != 0 {
		t.Fatalf("plaintext leaked in db: %d %v", n, err)
	}
	list, err := s.List(ctx)
	if err != nil || len(list) != 1 || list[0].ID != tok.ID {
		t.Fatalf("list %+v %v", list, err)
	}
}

func TestLookupAndRevoke(t *testing.T) {
	ctx := context.Background()
	s := newSvc(t)
	tok, plain, _ := s.Create(ctx, "a", ScopeReadBacktestProps)
	got, err := s.Lookup(ctx, plain)
	if err != nil || got.ID != tok.ID || got.Scope != ScopeReadBacktestProps {
		t.Fatalf("lookup %+v %v", got, err)
	}
	flip := "x"
	if strings.HasSuffix(plain, "x") {
		flip = "y"
	}
	if _, err := s.Lookup(ctx, plain[:len(plain)-1]+flip); err == nil {
		t.Fatal("tampered token accepted")
	}
	if _, err := s.Lookup(ctx, "garbage"); err == nil {
		t.Fatal("garbage accepted")
	}
	if _, err := s.Revoke(ctx, tok.ID); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Lookup(ctx, plain); err != ErrUnauth {
		t.Fatalf("revoked token: %v", err)
	}
	if _, err := s.Revoke(ctx, "nope"); err != ErrNotFound {
		t.Fatalf("revoke missing: %v", err)
	}
}

func TestCreateValidation(t *testing.T) {
	s := newSvc(t)
	for _, c := range [][2]string{{"", ScopeReadOnly}, {"x", "admin"}, {strings.Repeat("a", 81), ScopeReadOnly}} {
		if _, _, err := s.Create(context.Background(), c[0], c[1]); err != ErrInvalid {
			t.Fatalf("%v: %v", c, err)
		}
	}
}

func TestRateLimit(t *testing.T) {
	s := newSvc(t)
	now := time.Unix(1000, 0)
	s.Now = func() time.Time { return now }
	s.RateLimit = 3
	for i := 0; i < 3; i++ {
		if !s.Allow("t") {
			t.Fatalf("call %d blocked", i)
		}
	}
	if s.Allow("t") {
		t.Fatal("limit not enforced")
	}
	if !s.Allow("other") {
		t.Fatal("limit must be per token")
	}
	now = now.Add(61 * time.Second)
	if !s.Allow("t") {
		t.Fatal("window did not slide")
	}
}

func TestCallLogCapAndTouch(t *testing.T) {
	ctx := context.Background()
	s := newSvc(t)
	tok, _, _ := s.Create(ctx, "a", ScopeReadOnly)
	for i := 0; i < 520; i++ {
		if err := s.LogCall(ctx, Call{TokenID: tok.ID, Method: "tools/call", Tool: "x", Status: 200}); err != nil {
			t.Fatal(err)
		}
	}
	var n int
	_ = s.DB.QueryRow(`SELECT COUNT(*) FROM mcp_call_log`).Scan(&n)
	if n != 500 {
		t.Fatalf("log rows %d", n)
	}
	rec, _ := s.Recent(ctx, 20)
	if len(rec) != 20 || rec[0].ID < rec[1].ID {
		t.Fatalf("recent order %+v", rec[:2])
	}
	if err := s.Touch(ctx, tok.ID, "203.0.113.77:5000"); err != nil {
		t.Fatal(err)
	}
	list, _ := s.List(ctx)
	if list[0].CallCount != 1 || list[0].LastUsedIPMasked != "203.0.113.x" || list[0].LastUsedAt == 0 {
		t.Fatalf("touch %+v", list[0])
	}
}

func TestMaskIP(t *testing.T) {
	if MaskIP("2001:db8:1:2:3:4:5:6") != "2001:db8:1::/48" {
		t.Fatal(MaskIP("2001:db8:1:2:3:4:5:6"))
	}
	if MaskIP("nope") != "" {
		t.Fatal("bad ip")
	}
}
