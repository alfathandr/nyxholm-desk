package auth

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"database/sql"
	"encoding/base64"
	"errors"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

const (
	// RefreshTTL is the sliding refresh-token lifetime (blueprint §4.1: 7 days, rolling).
	RefreshTTL    = 7 * 24 * time.Hour
	rememberedTTL = 30 * 24 * time.Hour
	// refreshGrace tolerates two tabs refreshing at the same moment without treating it as theft.
	refreshGrace = 10 * time.Second
	touchEvery   = time.Minute
)

var (
	// ErrInvalidRefresh: unknown, expired or revoked refresh token.
	ErrInvalidRefresh = errors.New("auth: invalid refresh token")
	// ErrRefreshRace: the token was just rotated by a concurrent request; the client should retry with the new cookie.
	ErrRefreshRace = errors.New("auth: refresh raced")
	// ErrReuseDetected: an old refresh token was replayed; the whole session family has been revoked.
	ErrReuseDetected = errors.New("auth: refresh token reuse detected")
	// ErrNoSession: access token valid but session revoked/expired/unknown.
	ErrNoSession = errors.New("auth: no active session")
)

// Sessions manages device sessions, rotating refresh tokens and theft detection (blueprint §4.5).
type Sessions struct {
	st     *store.Store
	tokens *Tokens
	now    func() time.Time
}

// NewSessions returns a session manager.
func NewSessions(st *store.Store, tokens *Tokens) *Sessions {
	return &Sessions{st: st, tokens: tokens, now: time.Now}
}

// Issued is the result of creating or refreshing a session.
type Issued struct {
	SessionID     string
	AccessToken   string
	AccessExpiry  time.Time
	RefreshToken  string
	RefreshExpiry time.Time
}

func newRefreshToken() (token string, hash []byte, err error) {
	b := make([]byte, 32)
	if _, err = rand.Read(b); err != nil {
		return "", nil, err
	}
	token = base64.RawURLEncoding.EncodeToString(b)
	return token, hashRefresh(token), nil
}

func hashRefresh(token string) []byte {
	h := sha256.Sum256([]byte(token))
	return h[:]
}

// Create starts a new session (new family) after a successful passkey login.
func (s *Sessions) Create(ctx context.Context, deviceLabel, ip, country, passkeyID string) (*Issued, error) {
	return s.create(ctx, deviceLabel, ip, country, passkeyID, false)
}

func (s *Sessions) create(ctx context.Context, deviceLabel, ip, country, passkeyID string, remember bool) (*Issued, error) {
	rt, rh, err := newRefreshToken()
	if err != nil {
		return nil, err
	}
	id, fam := uuid.NewString(), uuid.NewString()
	now := s.now()
	exp := now.Add(RefreshTTL)
	if remember {
		exp = now.Add(rememberedTTL)
	}
	pk := sql.NullString{String: passkeyID, Valid: passkeyID != ""}
	tx, err := store.BeginWrite(ctx, s.st.DB)
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	if err := s.st.WithTx(tx).CreateSession(ctx, db.CreateSessionParams{
		ID: id, FamilyID: fam, RefreshHash: rh, DeviceLabel: deviceLabel, Ip: ip, Country: country,
		PasskeyID: pk, CreatedAt: now.Unix(), LastSeenAt: now.Unix(), ExpiresAt: exp.Unix(),
	}); err != nil {
		return nil, err
	}
	if remember {
		if _, err := tx.ExecContext(ctx, "INSERT INTO remembered_sessions (session_id, expires_at) VALUES ($1, $2)", id, exp.Unix()); err != nil {
			return nil, err
		}
	}
	if err := tx.Commit(); err != nil {
		return nil, err
	}
	at, atExp, err := s.tokens.IssueAccess(id)
	if err != nil {
		return nil, err
	}
	return &Issued{SessionID: id, AccessToken: at, AccessExpiry: atExp, RefreshToken: rt, RefreshExpiry: exp}, nil
}

// Refresh rotates the refresh token. Replaying an already-used token revokes the whole family.
func (s *Sessions) Refresh(ctx context.Context, refreshToken, ip string) (*Issued, error) {
	if refreshToken == "" {
		return nil, ErrInvalidRefresh
	}
	h := hashRefresh(refreshToken)
	now := s.now()

	sess, err := s.st.GetSessionByRefreshHash(ctx, h)
	if errors.Is(err, sql.ErrNoRows) {
		used, uerr := s.st.GetUsedRefresh(ctx, h)
		if uerr != nil {
			return nil, ErrInvalidRefresh
		}
		if now.Sub(time.Unix(used.UsedAt, 0)) <= refreshGrace {
			return nil, ErrRefreshRace
		}
		if rerr := s.st.RevokeFamily(ctx, db.RevokeFamilyParams{RevokedAt: sql.NullInt64{Int64: now.Unix(), Valid: true}, FamilyID: used.FamilyID}); rerr != nil {
			return nil, rerr
		}
		return nil, ErrReuseDetected
	}
	if err != nil {
		return nil, err
	}
	if sess.RevokedAt.Valid || now.Unix() >= sess.ExpiresAt {
		return nil, ErrInvalidRefresh
	}

	next, nh, err := newRefreshToken()
	if err != nil {
		return nil, err
	}
	exp := now.Add(RefreshTTL)
	var remembered int64
	if err := s.st.DB.QueryRowContext(ctx, "SELECT COALESCE((SELECT expires_at FROM remembered_sessions WHERE session_id = $1), 0)", sess.ID).Scan(&remembered); err != nil {
		return nil, err
	}
	if remembered != 0 {
		exp = time.Unix(remembered, 0)
	}
	err = s.st.Tx(ctx, func(q *db.Queries) error {
		if err := q.InsertUsedRefresh(ctx, db.InsertUsedRefreshParams{Hash: h, SessionID: sess.ID, FamilyID: sess.FamilyID, UsedAt: now.Unix()}); err != nil {
			return err
		}
		n, err := q.RotateSessionRefresh(ctx, db.RotateSessionRefreshParams{RefreshHash: nh, LastSeenAt: now.Unix(), ExpiresAt: exp.Unix(), Ip: ip, ID: sess.ID, OldHash: h})
		if err == nil && n == 0 {
			return ErrRefreshRace // another request rotated this token between the read above and here
		}
		return err
	})
	if err != nil {
		return nil, err
	}
	at, atExp, err := s.tokens.IssueAccess(sess.ID)
	if err != nil {
		return nil, err
	}
	return &Issued{SessionID: sess.ID, AccessToken: at, AccessExpiry: atExp, RefreshToken: next, RefreshExpiry: exp}, nil
}

// Authenticate validates an access token and returns its live session.
func (s *Sessions) Authenticate(ctx context.Context, accessToken string) (*db.Session, error) {
	sid, err := s.tokens.VerifyAccess(accessToken)
	if err != nil {
		return nil, ErrToken
	}
	sess, err := s.st.GetSession(ctx, sid)
	if err != nil {
		return nil, ErrNoSession
	}
	now := s.now()
	if sess.RevokedAt.Valid || now.Unix() >= sess.ExpiresAt {
		return nil, ErrNoSession
	}
	if now.Unix()-sess.LastSeenAt >= int64(touchEvery.Seconds()) {
		_ = s.st.TouchSession(ctx, db.TouchSessionParams{LastSeenAt: now.Unix(), ID: sid})
	}
	return &sess, nil
}

// BrowserSessionUntil returns the session expiry when the browser holds its current refresh cookie.
func (s *Sessions) BrowserSessionUntil(sess *db.Session, refreshToken string) time.Time {
	if refreshToken == "" || subtle.ConstantTimeCompare(hashRefresh(refreshToken), sess.RefreshHash) != 1 {
		return time.Time{}
	}
	expires := time.Unix(sess.ExpiresAt, 0)
	if sess.RevokedAt.Valid || !s.now().Before(expires) {
		return time.Time{}
	}
	return expires
}

// List returns active sessions.
func (s *Sessions) List(ctx context.Context) ([]db.Session, error) {
	return s.st.ListActiveSessions(ctx, s.now().Unix())
}

// Revoke revokes one session. It reports false if it did not exist or was already revoked.
func (s *Sessions) Revoke(ctx context.Context, id string) (bool, error) {
	n, err := s.st.RevokeSession(ctx, db.RevokeSessionParams{RevokedAt: sql.NullInt64{Int64: s.now().Unix(), Valid: true}, ID: id})
	return n > 0, err
}

// RevokeAllExcept revokes every session except keep ("" revokes all).
func (s *Sessions) RevokeAllExcept(ctx context.Context, keep string) error {
	at := sql.NullInt64{Int64: s.now().Unix(), Valid: true}
	if keep == "" {
		return s.st.RevokeAllSessions(ctx, at)
	}
	return s.st.RevokeAllSessionsExcept(ctx, db.RevokeAllSessionsExceptParams{RevokedAt: at, ID: keep})
}

// Prune deletes rotated-token hashes older than the refresh lifetime (called by the scheduler).
func (s *Sessions) Prune(ctx context.Context) error {
	return s.st.PruneUsedRefresh(ctx, s.now().Add(-rememberedTTL).Unix())
}

// ConstantTimeEqual compares two strings without leaking timing.
func ConstantTimeEqual(a, b string) bool {
	return subtle.ConstantTimeCompare([]byte(a), []byte(b)) == 1
}

// SetNowForTests replaces the clock (sessions and token expiry). Test-only.
func (s *Sessions) SetNowForTests(now func() time.Time) {
	s.now = now
	s.tokens.now = now
}

// Valid reports whether the session id is live (not revoked, not expired).
func (s *Sessions) Valid(ctx context.Context, id string) bool {
	sess, err := s.st.GetSession(ctx, id)
	return err == nil && !sess.RevokedAt.Valid && s.now().Unix() < sess.ExpiresAt
}
