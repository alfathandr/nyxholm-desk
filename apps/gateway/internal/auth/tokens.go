package auth

import (
	"crypto/hkdf"
	"crypto/sha256"
	"errors"
	"slices"
	"time"

	"github.com/lestrrat-go/jwx/v3/jwa"
	"github.com/lestrrat-go/jwx/v3/jwt"
)

const (
	// AccessTTL is the lifetime of the in-memory access token (blueprint §4.1).
	AccessTTL = 15 * time.Minute
	// StepUpTTL is how long a passkey re-verification stays valid (blueprint §4.5).
	StepUpTTL = 5 * time.Minute

	useAccess          = "access"
	useStepUp          = "stepup"
	useOperationStepUp = "trusted-stepup"
	tokenIss           = "nyxholm"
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

func (t *Tokens) issue(use, sessionID string, ttl time.Duration) (string, time.Time, error) {
	now := t.now()
	exp := now.Add(ttl)
	tok, err := jwt.NewBuilder().Issuer(tokenIss).Subject(sessionID).IssuedAt(now).Expiration(exp).Claim("use", use).Build()
	if err != nil {
		return "", time.Time{}, err
	}
	signed, err := jwt.Sign(tok, jwt.WithKey(jwa.HS256(), t.key))
	if err != nil {
		return "", time.Time{}, err
	}
	return string(signed), exp, nil
}

func (t *Tokens) verify(raw string, uses ...string) (string, error) {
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
	if err := tok.Get("use", &u); err != nil || !slices.Contains(uses, u) {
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

// IssueStepUp returns a 5-minute step-up token bound to sessionID.
func (t *Tokens) IssueStepUp(sessionID string) (string, time.Time, error) {
	return t.issue(useStepUp, sessionID, StepUpTTL)
}

func (t *Tokens) IssueOperationStepUp(sessionID string, until time.Time) (string, time.Time, error) {
	return t.issue(useOperationStepUp, sessionID, min(StepUpTTL, until.Sub(t.now())))
}

// VerifyStepUp checks that raw is a valid step-up token for exactly this session.
func (t *Tokens) VerifyStepUp(raw, sessionID string) error {
	sub, err := t.verify(raw, useStepUp)
	if err != nil || sub != sessionID {
		return ErrToken
	}
	return nil
}

func (t *Tokens) VerifyOperationStepUp(raw, sessionID string) error {
	sub, err := t.verify(raw, useStepUp, useOperationStepUp)
	if err != nil || sub != sessionID {
		return ErrToken
	}
	return nil
}
