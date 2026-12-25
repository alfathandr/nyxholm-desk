package crypto

import (
	"bytes"
	"crypto/rand"
	"errors"
	"testing"
)

func newKEK(t *testing.T) []byte {
	t.Helper()
	k := make([]byte, 32)
	if _, err := rand.Read(k); err != nil {
		t.Fatal(err)
	}
	return k
}

func TestSealOpenRoundTrip(t *testing.T) {
	e, _ := NewEnvelope(newKEK(t))
	for _, pt := range [][]byte{[]byte("ya29.refresh-token"), {}, bytes.Repeat([]byte{0xAB}, 10_000)} {
		blob, err := e.Seal(pt, []byte("integration:1"))
		if err != nil {
			t.Fatal(err)
		}
		got, err := e.Open(blob, []byte("integration:1"))
		if err != nil || !bytes.Equal(got, pt) {
			t.Fatalf("round trip failed: %v", err)
		}
	}
}

func TestSealIsRandomised(t *testing.T) {
	e, _ := NewEnvelope(newKEK(t))
	a, _ := e.Seal([]byte("x"), nil)
	b, _ := e.Seal([]byte("x"), nil)
	if bytes.Equal(a, b) {
		t.Fatal("two seals of the same plaintext must differ (random DEK + nonces)")
	}
}

func TestOpenRejectsTamperWrongAADWrongKEKAndShort(t *testing.T) {
	e, _ := NewEnvelope(newKEK(t))
	other, _ := NewEnvelope(newKEK(t))
	blob, _ := e.Seal([]byte("secret"), []byte("a"))

	if _, err := e.Open(blob, []byte("b")); !errors.Is(err, ErrDecrypt) {
		t.Fatal("wrong AAD must fail")
	}
	if _, err := other.Open(blob, []byte("a")); !errors.Is(err, ErrDecrypt) {
		t.Fatal("wrong KEK must fail")
	}
	for i := range blob { // flip every byte once
		mut := bytes.Clone(blob)
		mut[i] ^= 0x01
		if _, err := e.Open(mut, []byte("a")); !errors.Is(err, ErrDecrypt) {
			t.Fatalf("tamper at byte %d must fail", i)
		}
	}
	if _, err := e.Open(blob[:10], []byte("a")); !errors.Is(err, ErrDecrypt) {
		t.Fatal("truncated blob must fail")
	}
	if _, err := e.Open(nil, nil); !errors.Is(err, ErrDecrypt) {
		t.Fatal("nil blob must fail")
	}
}

func TestNewEnvelopeRejectsBadKey(t *testing.T) {
	if _, err := NewEnvelope(make([]byte, 16)); err == nil {
		t.Fatal("16-byte KEK must be rejected")
	}
}

func TestRewrapRotatesKEKWithoutChangingPlaintext(t *testing.T) {
	oldE, _ := NewEnvelope(newKEK(t))
	newE, _ := NewEnvelope(newKEK(t))
	blob, _ := oldE.Seal([]byte("token"), []byte("id"))
	re, err := oldE.Rewrap(blob, []byte("id"), newE)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := oldE.Open(re, []byte("id")); err == nil {
		t.Fatal("old KEK must no longer open the rewrapped blob")
	}
	got, err := newE.Open(re, []byte("id"))
	if err != nil || string(got) != "token" {
		t.Fatalf("rewrapped blob must open under new KEK: %v", err)
	}
	if _, err := oldE.Rewrap([]byte("short"), nil, newE); !errors.Is(err, ErrDecrypt) {
		t.Fatal("rewrap of invalid blob must fail")
	}
	if _, err := newE.Rewrap(blob, []byte("id"), oldE); !errors.Is(err, ErrDecrypt) {
		t.Fatal("rewrap with the wrong source KEK must fail")
	}
}

func TestZero(t *testing.T) {
	b := []byte{1, 2, 3}
	Zero(b)
	if !bytes.Equal(b, []byte{0, 0, 0}) {
		t.Fatal("Zero must clear the slice")
	}
}
