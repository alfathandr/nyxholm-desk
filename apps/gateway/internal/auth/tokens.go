package auth

import (
	"crypto/hkdf"
	"crypto/hmac"
	"crypto/sha256"
	"errors"
	"time"

	"github.com/lestrrat-go/jwx/v3/jwa"
	"github.com/lestrrat-go/jwx/v3/jwt"
)

const (
	// AccessTTL is the lifetime of the in-memory access token (blueprint §4.1).
	AccessTTL = 15 * time.Minute
	// deviceTTL is how long a browser is recognised after its last login.
	deviceTTL = 365 * 24 * time.Hour

	useAccess = "access"
	useDevice = "device"
	tokenIss  = "nyxholm"
)

// ErrToken is returned for any invalid token (no detail by design).
var ErrToken = errors.New("auth: invalid token")

// Tokens issues and verifies short-lived HS256 JWTs. The signing key is derived from the server KEK
// with HKDF, so it never exists in config and rotates with the KEK.
type Tokens struct {
	key []byte
	now func() time.Time
}

// NewTokens derives the signing key from kek.
func NewTokens(kek []byte) (*Tokens, error) {
	key, err := hkdf.Key(sha256.New, kek, nil, "nyxholm/token-signing/v1", 32)
	if err != nil {
		return nil, err
	}
	return &Tokens{key: key, now: time.Now}, nil
}

func (t *Tokens) issue(use, subject string, ttl time.Duration) (string, time.Time, error) {
	now := t.now()
	exp := now.Add(ttl)
	tok, err := jwt.NewBuilder().Issuer(tokenIss).Subject(subject).IssuedAt(now).Expiration(exp).Claim("use", use).Build()
	if err != nil {
		return "", time.Time{}, err
	}
	signed, err := jwt.Sign(tok, jwt.WithKey(jwa.HS256(), t.key))
	if err != nil {
		return "", time.Time{}, err
	}
	return string(signed), exp, nil
}

func (t *Tokens) verify(raw string, use string) (string, error) {
	tok, err := jwt.Parse([]byte(raw),
		jwt.WithKey(jwa.HS256(), t.key),
		jwt.WithIssuer(tokenIss),
		jwt.WithClock(jwt.ClockFunc(t.now)),
		jwt.WithValidate(true),
	)
	if err != nil {
		return "", ErrToken
	}
	var u string
	if err := tok.Get("use", &u); err != nil || u != use {
		return "", ErrToken
	}
	sub, ok := tok.Subject()
	if !ok || sub == "" {
		return "", ErrToken
	}
	return sub, nil
}

// IssueAccess returns a 15-minute access token bound to sessionID.
func (t *Tokens) IssueAccess(sessionID string) (string, time.Time, error) {
	return t.issue(useAccess, sessionID, AccessTTL)
}

// VerifyAccess returns the session id of a valid access token.
func (t *Tokens) VerifyAccess(raw string) (string, error) { return t.verify(raw, useAccess) }

// IssueDevice returns a signed marker for a browser that just signed in.
func (t *Tokens) IssueDevice(device string) (string, error) {
	raw, _, err := t.issue(useDevice, device, deviceTTL)
	return raw, err
}

// VerifyDevice returns the marker inside raw, or "" if it is not valid.
func (t *Tokens) VerifyDevice(raw string) string {
	device, _ := t.verify(raw, useDevice)
	return device
}

// CodeHash returns the keyed hash a one-time password code of a user is stored as. Six digits alone could be guessed
// from a plain hash.
func (t *Tokens) CodeHash(userID, code string) []byte {
	mac := hmac.New(sha256.New, t.key)
	mac.Write([]byte("password-code|" + userID + "|" + code))
	return mac.Sum(nil)
}
