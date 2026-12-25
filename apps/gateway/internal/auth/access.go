// Package auth implements gateway authentication (blueprint §4): Cloudflare Access JWT validation,
// Nyxholm passkey sessions with rotating refresh tokens, and step-up verification.
package auth

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/lestrrat-go/jwx/v3/jwk"
	"github.com/lestrrat-go/jwx/v3/jwt"
)

// ErrAccessDenied is returned for any Access JWT validation failure (no detail is exposed).
var ErrAccessDenied = errors.New("auth: cloudflare access token rejected")

// AccessVerifier validates the Cf-Access-Jwt-Assertion header at the gateway (not only at the edge).
type AccessVerifier struct {
	issuer   string
	certsURL string
	aud      string
	email    string
	client   *http.Client

	mu          sync.Mutex
	set         jwk.Set
	fetchedAt   time.Time
	lastRefresh time.Time
	ttl         time.Duration
	minRefresh  time.Duration
	now         func() time.Time
}

// NewAccessVerifier verifies tokens issued by team (e.g. "alfath.cloudflareaccess.com") for audience aud
// and the single allowed email. client must be the egress-restricted client.
func NewAccessVerifier(team, aud, allowedEmail string, client *http.Client) *AccessVerifier {
	return &AccessVerifier{
		issuer:     "https://" + team,
		certsURL:   "https://" + team + "/cdn-cgi/access/certs",
		aud:        aud,
		email:      strings.ToLower(allowedEmail),
		client:     client,
		ttl:        time.Hour,
		minRefresh: time.Minute,
		now:        time.Now,
	}
}

// SetCertsURLForTests points the verifier at a local JWKS server.
func (v *AccessVerifier) SetCertsURLForTests(u string) { v.certsURL = u }

// Verify checks signature, issuer, audience, expiry and email. It returns the verified email.
func (v *AccessVerifier) Verify(ctx context.Context, token string) (string, error) {
	if token == "" {
		return "", ErrAccessDenied
	}
	set, err := v.keys(ctx, false)
	if err != nil {
		return "", ErrAccessDenied
	}
	email, err := v.parse(token, set)
	if err != nil {
		// Unknown key id => keys may have rotated: refresh once (rate limited) and retry.
		if fresh, rerr := v.keys(ctx, true); rerr == nil {
			email, err = v.parse(token, fresh)
		}
	}
	if err != nil {
		return "", ErrAccessDenied
	}
	return email, nil
}

func (v *AccessVerifier) parse(token string, set jwk.Set) (string, error) {
	tok, err := jwt.Parse([]byte(token),
		jwt.WithKeySet(set),
		jwt.WithIssuer(v.issuer),
		jwt.WithAudience(v.aud),
		jwt.WithClock(jwt.ClockFunc(v.now)),
		jwt.WithAcceptableSkew(30*time.Second),
		jwt.WithValidate(true),
	)
	if err != nil {
		return "", err
	}
	var email string
	if err := tok.Get("email", &email); err != nil || strings.ToLower(email) != v.email {
		return "", fmt.Errorf("email mismatch")
	}
	return strings.ToLower(email), nil
}

func (v *AccessVerifier) keys(ctx context.Context, force bool) (jwk.Set, error) {
	v.mu.Lock()
	defer v.mu.Unlock()
	now := v.now()
	if v.set != nil && !force && now.Sub(v.fetchedAt) < v.ttl {
		return v.set, nil
	}
	if force && v.set != nil && now.Sub(v.lastRefresh) < v.minRefresh {
		return v.set, nil // do not let bad tokens hammer Cloudflare
	}
	v.lastRefresh = now
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, v.certsURL, nil)
	if err != nil {
		return nil, err
	}
	resp, err := v.client.Do(req)
	if err != nil {
		return v.stale(err)
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		return v.stale(fmt.Errorf("jwks status %d", resp.StatusCode))
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return v.stale(err)
	}
	set, err := jwk.Parse(body)
	if err != nil || set.Len() == 0 {
		return v.stale(errors.New("jwks invalid"))
	}
	v.set, v.fetchedAt = set, now
	return set, nil
}

// stale serves the last good key set when a refresh fails (fail closed only if we never had keys).
func (v *AccessVerifier) stale(err error) (jwk.Set, error) {
	if v.set != nil {
		return v.set, nil
	}
	return nil, err
}
