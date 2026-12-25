package escrow

import (
	"bytes"
	"crypto/ecdh"
	"crypto/rand"
	"encoding/base64"
	"errors"
	"testing"
)

func keypair(t *testing.T) (priv, pub []byte) {
	t.Helper()
	k, err := ecdh.X25519().GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	return k.Bytes(), k.PublicKey().Bytes()
}

func TestSealOpenRoundTrip(t *testing.T) {
	priv, pub := keypair(t)
	info := Info("11111111-1111-4111-8111-111111111111", "google")
	blob, err := Seal(pub, info, []byte(`{"refresh_token":"1//abc"}`))
	if err != nil {
		t.Fatal(err)
	}
	if bytes.Contains(blob, []byte("1//abc")) {
		t.Fatal("blob must not contain plaintext")
	}
	got, err := Open(priv, info, blob)
	if err != nil || string(got) != `{"refresh_token":"1//abc"}` {
		t.Fatalf("open: %q %v", got, err)
	}
}

func TestOpenRejectsWrongKeyContextAndTampering(t *testing.T) {
	priv, pub := keypair(t)
	otherPriv, _ := keypair(t)
	info := Info("id-1", "google")
	blob, _ := Seal(pub, info, []byte("secret"))

	if _, err := Open(otherPriv, info, blob); !errors.Is(err, ErrOpen) {
		t.Fatal("wrong key must fail")
	}
	if _, err := Open(priv, Info("id-2", "google"), blob); !errors.Is(err, ErrOpen) {
		t.Fatal("blob swapped to another integration id must fail (context binding)")
	}
	if _, err := Open(priv, Info("id-1", "github"), blob); !errors.Is(err, ErrOpen) {
		t.Fatal("blob swapped to another provider must fail")
	}
	for i := 0; i < len(blob); i += 7 {
		bad := bytes.Clone(blob)
		bad[i] ^= 1
		if _, err := Open(priv, info, bad); !errors.Is(err, ErrOpen) {
			t.Fatalf("tamper at %d must fail", i)
		}
	}
	if _, err := Open(priv, info, blob[:10]); !errors.Is(err, ErrOpen) {
		t.Fatal("truncated blob must fail")
	}
	if _, err := Open([]byte("short"), info, blob); !errors.Is(err, ErrOpen) {
		t.Fatal("bad private key must fail")
	}
}

func TestSealIsRandomisedPerCall(t *testing.T) {
	_, pub := keypair(t)
	a, _ := Seal(pub, nil, []byte("x"))
	b, _ := Seal(pub, nil, []byte("x"))
	if bytes.Equal(a, b) {
		t.Fatal("ephemeral key makes every blob unique")
	}
}

func TestKeyParsing(t *testing.T) {
	_, pub := keypair(t)
	if _, err := ParsePublicKey(base64.RawURLEncoding.EncodeToString(pub)); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []string{"", "AAAA", "!!!", base64.RawURLEncoding.EncodeToString(make([]byte, 31))} {
		if _, err := ParsePublicKey(bad); err == nil {
			t.Fatalf("public key %q must be rejected", bad)
		}
		if _, err := ParsePrivateKey(bad); err == nil {
			t.Fatalf("private key %q must be rejected", bad)
		}
	}
	if _, err := Seal([]byte("short"), nil, nil); err == nil {
		t.Fatal("Seal with a bad public key must fail")
	}
	if _, err := ParsePrivateKey(base64.RawURLEncoding.EncodeToString(make([]byte, 32))); err != nil {
		t.Fatal(err)
	}
}
