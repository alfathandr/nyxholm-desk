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
	step, _, _ := tk.IssueStepUp("s")
	if _, err := tk.VerifyAccess(step); err == nil {
		t.Fatal("step-up token must not work as access token")
	}
	if err := tk.VerifyStepUp(access, "s"); err == nil {
		t.Fatal("access token must not work as step-up token")
	}
}

func TestStepUpBoundToSessionAndShortLived(t *testing.T) {
	tk := newTokens(t, 1)
	raw, exp, _ := tk.IssueStepUp("s1")
	if time.Until(exp) > 5*time.Minute+time.Second {
		t.Fatal("step-up must live at most 5 minutes")
	}
	if err := tk.VerifyStepUp(raw, "s1"); err != nil {
		t.Fatal(err)
	}
	if err := tk.VerifyStepUp(raw, "s2"); err == nil {
		t.Fatal("step-up token must be bound to its session")
	}
	tk.now = func() time.Time { return time.Now().Add(6 * time.Minute) }
	if err := tk.VerifyStepUp(raw, "s1"); err == nil {
		t.Fatal("expired step-up must be rejected")
	}
}

func TestOperationStepUpExpiresWithTheBrowserSession(t *testing.T) {
	tk := newTokens(t, 1)
	now := time.Now().Truncate(time.Second)
	tk.now = func() time.Time { return now }
	until := now.Add(time.Minute)
	raw, exp, err := tk.IssueOperationStepUp("s1", until)
	if err != nil || !exp.Equal(until) {
		t.Fatalf("operational token expiry: %v, %v", exp, err)
	}
	if err := tk.VerifyOperationStepUp(raw, "s1"); err != nil {
		t.Fatal(err)
	}
	if err := tk.VerifyStepUp(raw, "s1"); err == nil {
		t.Fatal("operational token must not count as a passkey assertion")
	}
	now = until.Add(time.Second)
	if err := tk.VerifyOperationStepUp(raw, "s1"); err == nil {
		t.Fatal("operational token must end when the browser session expires")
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
