package auth

import (
	"bytes"
	"context"
	"errors"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/authtest"
)

const (
	rpID   = "app.alfathandr.tech"
	origin = "https://app.alfathandr.tech"
)

func newPasskeys(t *testing.T) *Passkeys {
	t.Helper()
	p, err := NewPasskeys(memStore(t), rpID, origin, ownerEmail)
	if err != nil {
		t.Fatal(err)
	}
	return p
}

func registered(t *testing.T, p *Passkeys) (*authtest.Authenticator, string) {
	t.Helper()
	va := authtest.New(t, rpID, origin)
	opts, cid, err := p.BeginRegistration(context.Background(), "MacBook")
	if err != nil {
		t.Fatal(err)
	}
	id, _, err := p.FinishRegistration(context.Background(), cid, va.Register(opts), "")
	if err != nil {
		t.Fatalf("register: %v", err)
	}
	return va, id
}

func TestRegisterThenLoginAndStepUp(t *testing.T) {
	ctx := context.Background()
	p := newPasskeys(t)
	va, id := registered(t, p)
	if n, _ := p.Count(ctx); n != 1 {
		t.Fatal("one passkey stored")
	}
	rows, _ := p.st.ListPasskeys(ctx)
	if rows[0].Label != "MacBook" || rows[0].Prf != 1 {
		t.Fatalf("label/prf not stored: %+v", rows[0])
	}

	for _, kind := range []string{KindLogin, KindStepUp} {
		opts, cid, err := p.BeginAssertion(ctx, kind)
		if err != nil {
			t.Fatal(err)
		}
		got, err := p.FinishAssertion(ctx, kind, cid, va.Assert(opts))
		if err != nil || got != id {
			t.Fatalf("%s: id=%q err=%v", kind, got, err)
		}
	}
	rows, _ = p.st.ListPasskeys(ctx)
	if !rows[0].LastUsedAt.Valid {
		t.Fatal("last_used_at must be updated")
	}
}

func TestCeremonyIsSingleUseKindBoundAndExpires(t *testing.T) {
	ctx := context.Background()
	p := newPasskeys(t)
	va, _ := registered(t, p)

	opts, cid, _ := p.BeginAssertion(ctx, KindLogin)
	resp := va.Assert(opts)
	if _, err := p.FinishAssertion(ctx, KindStepUp, cid, resp); !errors.Is(err, ErrCeremony) {
		t.Fatalf("login ceremony must not finish as step-up: %v", err)
	}
	// The failed attempt consumed the ceremony: replay is impossible.
	if _, err := p.FinishAssertion(ctx, KindLogin, cid, resp); !errors.Is(err, ErrCeremony) {
		t.Fatalf("ceremony must be single use: %v", err)
	}

	opts, cid, _ = p.BeginAssertion(ctx, KindLogin)
	resp = va.Assert(opts)
	p.now = func() time.Time { return time.Now().Add(6 * time.Minute) }
	if _, err := p.FinishAssertion(ctx, KindLogin, cid, resp); !errors.Is(err, ErrCeremony) {
		t.Fatalf("expired ceremony must fail: %v", err)
	}
	if _, err := p.FinishAssertion(ctx, KindLogin, "unknown", resp); !errors.Is(err, ErrCeremony) {
		t.Fatal("unknown ceremony")
	}
	if _, _, err := p.BeginAssertion(ctx, "bogus"); !errors.Is(err, ErrCeremony) {
		t.Fatal("unknown kind")
	}
}

func TestAssertionRejections(t *testing.T) {
	ctx := context.Background()
	p := newPasskeys(t)
	va, _ := registered(t, p)

	t.Run("wrong user handle", func(t *testing.T) {
		opts, cid, _ := p.BeginAssertion(ctx, KindLogin)
		if _, err := p.FinishAssertion(ctx, KindLogin, cid, va.AssertWith(opts, []byte("someone-else"), 0x05)); !errors.Is(err, ErrPasskey) {
			t.Fatalf("got %v", err)
		}
	})
	t.Run("user verification missing", func(t *testing.T) {
		opts, cid, _ := p.BeginAssertion(ctx, KindLogin)
		if _, err := p.FinishAssertion(ctx, KindLogin, cid, va.AssertWith(opts, va.Handle, 0x01)); !errors.Is(err, ErrPasskey) {
			t.Fatalf("UP-only assertion must be rejected, got %v", err)
		}
	})
	t.Run("signature from another key", func(t *testing.T) {
		evil := authtest.New(t, rpID, origin)
		evil.CredID, evil.Handle = va.CredID, va.Handle
		opts, cid, _ := p.BeginAssertion(ctx, KindLogin)
		if _, err := p.FinishAssertion(ctx, KindLogin, cid, evil.Assert(opts)); !errors.Is(err, ErrPasskey) {
			t.Fatalf("got %v", err)
		}
	})
	t.Run("wrong origin", func(t *testing.T) {
		phish := *va
		phish.Origin = "https://app.alfathandr.tech.evil.example"
		opts, cid, _ := p.BeginAssertion(ctx, KindLogin)
		if _, err := p.FinishAssertion(ctx, KindLogin, cid, phish.Assert(opts)); !errors.Is(err, ErrPasskey) {
			t.Fatalf("phishing origin must be rejected, got %v", err)
		}
	})
	t.Run("garbage", func(t *testing.T) {
		_, cid, _ := p.BeginAssertion(ctx, KindLogin)
		if _, err := p.FinishAssertion(ctx, KindLogin, cid, []byte(`{"id":1}`)); !errors.Is(err, ErrPasskey) {
			t.Fatalf("got %v", err)
		}
	})
}

func TestClonedAuthenticatorCounterRollbackRejected(t *testing.T) {
	ctx := context.Background()
	p := newPasskeys(t)
	va, _ := registered(t, p)
	for i := 0; i < 3; i++ {
		opts, cid, _ := p.BeginAssertion(ctx, KindLogin)
		if _, err := p.FinishAssertion(ctx, KindLogin, cid, va.Assert(opts)); err != nil {
			t.Fatal(err)
		}
	}
	va.Counter = 0 // a clone starts counting again from a lower value
	opts, cid, _ := p.BeginAssertion(ctx, KindLogin)
	if _, err := p.FinishAssertion(ctx, KindLogin, cid, va.Assert(opts)); !errors.Is(err, ErrCloneWarning) {
		t.Fatalf("counter rollback must be flagged, got %v", err)
	}
}

func TestRegistrationRejectsBadAttestationAndDuplicateCredential(t *testing.T) {
	ctx := context.Background()
	p := newPasskeys(t)
	va := authtest.New(t, rpID, origin)
	_, cid, _ := p.BeginRegistration(ctx, "x")
	if _, err := pFinish(p, ctx, cid, []byte(`{}`)); !errors.Is(err, ErrPasskey) {
		t.Fatalf("garbage: %v", err)
	}
	opts, cid, _ := p.BeginRegistration(ctx, "x")
	wrong := authtest.New(t, rpID, "https://evil.example")
	if _, err := pFinish(p, ctx, cid, wrong.Register(opts)); !errors.Is(err, ErrPasskey) {
		t.Fatalf("wrong origin: %v", err)
	}
	opts, cid, _ = p.BeginRegistration(ctx, "x")
	if _, err := pFinish(p, ctx, cid, va.Register(opts)); err != nil {
		t.Fatal(err)
	}
	// Registering a second device excludes the first credential.
	opts2, _, _ := p.BeginRegistration(ctx, "y")
	_, raw := authtest.ChallengeOf(t, opts2)
	if !bytes.Contains(raw, []byte(authtest.B64(va.CredID))) {
		t.Fatal("existing credential must be listed in excludeCredentials")
	}
	if n, _ := p.Count(ctx); n != 1 {
		t.Fatalf("count=%d", n)
	}
}

func TestDeleteKeepsLastPasskey(t *testing.T) {
	ctx := context.Background()
	p := newPasskeys(t)
	_, first := registered(t, p)
	if _, err := p.Delete(ctx, first); !errors.Is(err, ErrLastPasskey) {
		t.Fatalf("last passkey must not be deletable: %v", err)
	}
	if ok, err := p.Delete(ctx, "nope"); ok || err != nil {
		t.Fatalf("deleting unknown with one left: ok=%v err=%v", ok, err)
	}
	_, second := registered(t, p)
	if ok, err := p.Delete(ctx, second); !ok || err != nil {
		t.Fatalf("delete second: %v %v", ok, err)
	}
	if ok, _ := p.Delete(ctx, second); ok {
		t.Fatal("already deleted")
	}
}

func TestCeremonyStoreIsBounded(t *testing.T) {
	ctx := context.Background()
	p := newPasskeys(t)
	registered(t, p)
	var err error
	for i := 0; i < maxCeremonies+5; i++ {
		_, _, err = p.BeginAssertion(ctx, KindLogin)
	}
	if !errors.Is(err, ErrCeremony) {
		t.Fatalf("ceremony map must be bounded, got %v", err)
	}
}

func pFinish(p *Passkeys, ctx context.Context, cid string, cred []byte) (string, error) {
	id, _, err := p.FinishRegistration(ctx, cid, cred, "")
	return id, err
}

func TestAssertionOnlyOffersRegisteredCredentials(t *testing.T) {
	ctx := context.Background()
	p := newPasskeys(t)
	va, _ := registered(t, p)
	opts, _, err := p.BeginAssertion(ctx, KindLogin)
	if err != nil {
		t.Fatal(err)
	}
	_, raw := authtest.ChallengeOf(t, opts)
	if !bytes.Contains(raw, []byte(authtest.B64(va.CredID))) || !bytes.Contains(raw, []byte("allowCredentials")) {
		t.Fatalf("login options must list the registered credential: %s", raw)
	}
	// A passkey from a previous installation (unknown credential id) must be refused even with a valid signature.
	stale := authtest.New(t, rpID, origin)
	stale.Handle = va.Handle
	opts, cid, _ := p.BeginAssertion(ctx, KindLogin)
	if _, err := p.FinishAssertion(ctx, KindLogin, cid, stale.Assert(opts)); !errors.Is(err, ErrPasskey) {
		t.Fatalf("stale passkey must be rejected: %v", err)
	}
	// With no registered passkeys there is nothing to assert against.
	if _, _, err := newPasskeys(t).BeginAssertion(ctx, KindLogin); err == nil {
		t.Fatal("no credentials: BeginAssertion must fail")
	}
}
