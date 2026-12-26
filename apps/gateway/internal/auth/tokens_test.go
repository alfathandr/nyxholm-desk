package auth

import (
	"bytes"
	"testing"
	"time"
)

func newTokens(t *testing.T, kekByte byte) *Tokens {
	t.Helper()
	tk, err := NewTokens(bytes.Repeat([]byte{kekByte}, 32))
	if err != nil {
		t.Fatal(err)
	}
	return tk
}

func TestAccessTokenRoundTripAndExpiry(t *testing.T) {
	tk := newTokens(t, 1)
	raw, exp, err := tk.IssueAccess("sess-1")
	if err != nil {
		t.Fatal(err)
	}
	if d := time.Until(exp); d < 14*time.Minute || d > 15*time.Minute+time.Second {
		t.Fatalf("access ttl %v", d)
	}
	if sid, err := tk.VerifyAccess(raw); err != nil || sid != "sess-1" {
		t.Fatalf("sid=%q err=%v", sid, err)
	}
	tk.now = func() time.Time { return time.Now().Add(16 * time.Minute) }
	if _, err := tk.VerifyAccess(raw); err == nil {
		t.Fatal("expired access token must be rejected")
	}
}

func TestTokensAreNotInterchangeable(t *testing.T) {
	tk := newTokens(t, 1)
	access, _, _ := tk.IssueAccess("s")
	device, err := tk.IssueDevice("u|d")
	if err != nil || tk.VerifyDevice(device) != "u|d" {
		t.Fatalf("device marker: %v", err)
	}
	if _, err := tk.VerifyAccess(device); err == nil {
		t.Fatal("a device marker must not work as an access token")
	}
	if tk.VerifyDevice(access) != "" {
		t.Fatal("an access token must not work as a device marker")
	}
}

func TestTokensRejectForeignKeyTamperAndGarbage(t *testing.T) {
	a, b := newTokens(t, 1), newTokens(t, 2)
	raw, _, _ := a.IssueAccess("s")
	if _, err := b.VerifyAccess(raw); err == nil {
		t.Fatal("token signed under another KEK must be rejected")
	}
	if _, err := a.VerifyAccess(raw + "x"); err == nil {
		t.Fatal("tampered token must be rejected")
	}
	for _, g := range []string{"", "a.b.c", "eyJhbGciOiJub25lIn0.e30."} {
		if _, err := a.VerifyAccess(g); err == nil {
			t.Fatalf("garbage %q must be rejected", g)
		}
	}
}
