package auth

import (
	"context"
	"crypto/rand"
	"crypto/rsa"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/lestrrat-go/jwx/v3/jwa"
	"github.com/lestrrat-go/jwx/v3/jwk"
	"github.com/lestrrat-go/jwx/v3/jwt"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
)

const (
	team       = "alfath.cloudflareaccess.com"
	aud        = "aud-123"
	ownerEmail = "alfathandr@gmail.com"
)

type jwksServer struct {
	srv   *httptest.Server
	hits  atomic.Int32
	keyID string
	priv  *rsa.PrivateKey
}

func newJWKS(t *testing.T, kid string) *jwksServer {
	t.Helper()
	priv, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	s := &jwksServer{keyID: kid, priv: priv}
	s.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		s.hits.Add(1)
		pub, _ := jwk.Import(priv.Public())
		_ = pub.Set(jwk.KeyIDKey, s.keyID)
		_ = pub.Set(jwk.AlgorithmKey, jwa.RS256())
		set := jwk.NewSet()
		_ = set.AddKey(pub)
		_ = json.NewEncoder(w).Encode(set)
	}))
	t.Cleanup(s.srv.Close)
	return s
}

func (s *jwksServer) token(t *testing.T, mut func(b *jwt.Builder)) string {
	t.Helper()
	b := jwt.NewBuilder().Issuer("https://"+team).Audience([]string{aud}).Expiration(time.Now().Add(time.Hour)).IssuedAt(time.Now()).Claim("email", ownerEmail)
	if mut != nil {
		mut(b)
	}
	tok, err := b.Build()
	if err != nil {
		t.Fatal(err)
	}
	priv, _ := jwk.Import(s.priv)
	_ = priv.Set(jwk.KeyIDKey, s.keyID)
	signed, err := jwt.Sign(tok, jwt.WithKey(jwa.RS256(), priv))
	if err != nil {
		t.Fatal(err)
	}
	return string(signed)
}

func verifierFor(s *jwksServer) *AccessVerifier {
	v := NewAccessVerifier(team, aud, ownerEmail, egress.NewPolicy().AllowPrivateForTests().Client(2*time.Second))
	v.SetCertsURLForTests(s.srv.URL)
	return v
}

func TestAccessAcceptsValidToken(t *testing.T) {
	s := newJWKS(t, "k1")
	email, err := verifierFor(s).Verify(context.Background(), s.token(t, nil))
	if err != nil || email != ownerEmail {
		t.Fatalf("email=%q err=%v", email, err)
	}
}

func TestAccessRejects(t *testing.T) {
	s := newJWKS(t, "k1")
	v := verifierFor(s)
	cases := map[string]string{
		"empty":          "",
		"garbage":        "not.a.jwt",
		"wrong audience": s.token(t, func(b *jwt.Builder) { b.Audience([]string{"other"}) }),
		"wrong issuer":   s.token(t, func(b *jwt.Builder) { b.Issuer("https://evil.cloudflareaccess.com") }),
		"expired":        s.token(t, func(b *jwt.Builder) { b.Expiration(time.Now().Add(-time.Hour)) }),
		"wrong email":    s.token(t, func(b *jwt.Builder) { b.Claim("email", "attacker@example.com") }),
		"no email":       s.token(t, func(b *jwt.Builder) { b.Claim("email", "") }),
	}
	other := newJWKS(t, "k1") // same kid, different key => signature mismatch
	cases["bad signature"] = other.token(t, nil)
	for name, tok := range cases {
		t.Run(name, func(t *testing.T) {
			if _, err := v.Verify(context.Background(), tok); err == nil {
				t.Fatal("must be rejected")
			}
		})
	}
}

func TestAccessEmailIsCaseInsensitive(t *testing.T) {
	s := newJWKS(t, "k1")
	if _, err := verifierFor(s).Verify(context.Background(), s.token(t, func(b *jwt.Builder) { b.Claim("email", "AlfathAndr@Gmail.com") })); err != nil {
		t.Fatal(err)
	}
}

func TestAccessKeyRotationRefreshesOnce(t *testing.T) {
	s := newJWKS(t, "k1")
	v := verifierFor(s)
	if _, err := v.Verify(context.Background(), s.token(t, nil)); err != nil {
		t.Fatal(err)
	}
	hits := s.hits.Load()
	if _, err := v.Verify(context.Background(), s.token(t, nil)); err != nil || s.hits.Load() != hits {
		t.Fatal("valid tokens must use the cached key set")
	}
	// Rotation: server now has a new key; a token signed with it must verify after one forced refresh.
	now := time.Now().Add(2 * time.Minute)
	v.now = func() time.Time { return now }
	rotated := newJWKS(t, "k2")
	v.SetCertsURLForTests(rotated.srv.URL)
	if _, err := v.Verify(context.Background(), rotated.token(t, nil)); err != nil {
		t.Fatalf("rotated key must verify: %v", err)
	}
}

func TestAccessRefreshIsRateLimited(t *testing.T) {
	s := newJWKS(t, "k1")
	v := verifierFor(s)
	_, _ = v.Verify(context.Background(), s.token(t, nil))
	before := s.hits.Load()
	for i := 0; i < 20; i++ {
		_, _ = v.Verify(context.Background(), "x.y.z")
	}
	if s.hits.Load()-before > 1 {
		t.Fatalf("bad tokens triggered %d JWKS fetches", s.hits.Load()-before)
	}
}

func TestAccessFailsClosedWithoutKeys(t *testing.T) {
	down := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(500) }))
	defer down.Close()
	v := NewAccessVerifier(team, aud, ownerEmail, egress.NewPolicy().AllowPrivateForTests().Client(time.Second))
	v.SetCertsURLForTests(down.URL)
	s := newJWKS(t, "k1")
	if _, err := v.Verify(context.Background(), s.token(t, nil)); err == nil {
		t.Fatal("no key set available must reject")
	}
}

func TestAccessServesStaleKeysWhenRefreshFails(t *testing.T) {
	s := newJWKS(t, "k1")
	v := verifierFor(s)
	tok := s.token(t, func(b *jwt.Builder) { b.Expiration(time.Now().Add(24 * time.Hour)) })
	if _, err := v.Verify(context.Background(), tok); err != nil {
		t.Fatal(err)
	}
	s.srv.Close()
	v.now = func() time.Time { return time.Now().Add(3 * time.Hour) } // cache expired, endpoint down
	if _, err := v.Verify(context.Background(), tok); err != nil {
		t.Fatalf("stale key set must keep working during an outage: %v", err)
	}
}
