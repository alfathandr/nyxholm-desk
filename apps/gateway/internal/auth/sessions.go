package auth

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"database/sql"
	"encoding/base64"
	"errors"
	"sync"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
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
	st         *store.Store
	tokens     *Tokens
	now        func() time.Time
	touchSlots chan struct{}
	touching   sync.Map
}

// NewSessions returns a session manager.
func NewSessions(st *store.Store, tokens *Tokens) *Sessions {
	return &Sessions{
		st:         st,
		tokens:     tokens,
		now:        time.Now,
		touchSlots: make(chan struct{}, 4),
	}
}

func (s *Sessions) touchAsync(sid string, ts int64) {
	if s.touchSlots == nil {
		return
	}
	if _, loaded := s.touching.LoadOrStore(sid, struct{}{}); loaded {
		return
	}
	select {
	case s.touchSlots <- struct{}{}:
		go func() {
			defer func() {
				<-s.touchSlots
				s.touching.Delete(sid)
			}()
			tctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			_ = s.st.TouchSession(tctx, db.TouchSessionParams{LastSeenAt: ts, ID: sid})
		}()
	default:
		s.touching.Delete(sid)
	}
}

// Issued is the result of creating or refreshing a session.
type Issued struct {
	SessionID     string
	UserID        string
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

// Device describes the browser a session is created for.
type Device struct{ Label, IP, Country string }

// Create starts a new session (new family) for a user whose password was just checked. It fails with ErrBadLogin
// if the user was disabled or got another password in the meantime.
func (s *Sessions) Create(ctx context.Context, user *db.User, d Device, remember bool) (*Issued, error) {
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
	tx, err := store.BeginWrite(ctx, s.st.DB)
	if err != nil {
		return nil, err
	}
	defer func() { _ = tx.Rollback() }()
	q := s.st.WithTx(tx)
	if cur, err := q.GetUser(ctx, user.ID); err != nil {
		return nil, err
	} else if cur.DisabledAt.Valid || cur.PasswordHash != user.PasswordHash {
		return nil, ErrBadLogin
	}
	if err := q.CreateSession(ctx, db.CreateSessionParams{
		ID: id, UserID: user.ID, FamilyID: fam, RefreshHash: rh, DeviceLabel: d.Label, Ip: d.IP, Country: d.Country,
		CreatedAt: now.Unix(), LastSeenAt: now.Unix(), ExpiresAt: exp.Unix(),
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
	return &Issued{SessionID: id, UserID: user.ID, AccessToken: at, AccessExpiry: atExp, RefreshToken: rt, RefreshExpiry: exp}, nil
}

// Refresh rotates the refresh token. Replaying an already-used token revokes the whole family.
func (s *Sessions) Refresh(ctx context.Context, refreshToken, ip string) (*Issued, error) {
	if refreshToken == "" {
		return nil, ErrInvalidRefresh
	}
	h := hashRefresh(refreshToken)
	now := s.now()

	next, nh, err := newRefreshToken()
	if err != nil {
		return nil, err
	}

	var (
		sess     db.Session
		exp      time.Time
		reuseErr error
	)
	tx, err := store.BeginWrite(ctx, s.st.DB)
	if err != nil {
		return nil, err
	}
	q := s.st.Queries.WithTx(tx)
	err = func() error {
		var qerr error
		sess, qerr = q.GetSessionByRefreshHash(ctx, h)
		if errors.Is(qerr, sql.ErrNoRows) {
			used, uerr := q.GetUsedRefresh(ctx, h)
			if uerr != nil {
				return ErrInvalidRefresh
			}
			if now.Sub(time.Unix(used.UsedAt, 0)) <= refreshGrace {
				return ErrRefreshRace
			}
			if rerr := q.RevokeFamily(ctx, db.RevokeFamilyParams{RevokedAt: sql.NullInt64{Int64: now.Unix(), Valid: true}, FamilyID: used.FamilyID}); rerr != nil {
				return rerr
			}
			// Commit the family revocation before returning ErrReuseDetected.
			reuseErr = ErrReuseDetected
			return nil
		}
		if qerr != nil {
			return qerr
		}
		if _, qerr := q.GetLiveSession(ctx, db.GetLiveSessionParams{ID: sess.ID, Now: now.Unix()}); errors.Is(qerr, sql.ErrNoRows) {
			return ErrInvalidRefresh
		} else if qerr != nil {
			return qerr
		}
		exp = now.Add(RefreshTTL)
		var remembered int64
		if qerr := tx.QueryRowContext(ctx, "SELECT COALESCE((SELECT expires_at FROM remembered_sessions WHERE session_id = $1), 0)", sess.ID).Scan(&remembered); qerr != nil {
			return qerr
		}
		if remembered != 0 {
			exp = time.Unix(remembered, 0)
		}
		if qerr := q.InsertUsedRefresh(ctx, db.InsertUsedRefreshParams{Hash: h, SessionID: sess.ID, FamilyID: sess.FamilyID, UsedAt: now.Unix()}); qerr != nil {
			return qerr
		}
		n, qerr := q.RotateSessionRefresh(ctx, db.RotateSessionRefreshParams{RefreshHash: nh, LastSeenAt: now.Unix(), ExpiresAt: exp.Unix(), Ip: ip, ID: sess.ID, OldHash: h})
		if qerr == nil && n == 0 {
			return ErrRefreshRace
		}
		return qerr
	}()
	if err != nil {
		_ = tx.Rollback()
		return nil, err
	}
	if err := tx.Commit(); err != nil {
		return nil, err
	}
	if reuseErr != nil {
		return nil, reuseErr
	}
	at, atExp, err := s.tokens.IssueAccess(sess.ID)
	if err != nil {
		return nil, err
	}
	return &Issued{SessionID: sess.ID, UserID: sess.UserID, AccessToken: at, AccessExpiry: atExp, RefreshToken: next, RefreshExpiry: exp}, nil
}

// Authenticate validates an access token and returns its user and live session.
func (s *Sessions) Authenticate(ctx context.Context, accessToken string) (Principal, error) {
	sid, err := s.tokens.VerifyAccess(accessToken)
	if err != nil {
		return Principal{}, ErrToken
	}
	now := s.now()
	row, err := s.st.GetLiveSession(ctx, db.GetLiveSessionParams{ID: sid, Now: now.Unix()})
	if errors.Is(err, sql.ErrNoRows) {
		return Principal{}, ErrNoSession
	}
	if err != nil {
		return Principal{}, err
	}
	bots := AllBots
	if row.User.Role != string(api.Admin) {
		if bots, err = s.st.ListUserBots(ctx, row.User.ID); err != nil {
			return Principal{}, err
		}
	}
	if now.Unix()-row.Session.LastSeenAt >= int64(touchEvery.Seconds()) {
		s.touchAsync(sid, now.Unix())
	}
	return Principal{Email: row.User.Email, User: &row.User, Session: &row.Session, Bots: bots}, nil
}

// List returns the active sessions of a user.
func (s *Sessions) List(ctx context.Context, userID string) ([]db.Session, error) {
	return s.st.ListActiveSessions(ctx, db.ListActiveSessionsParams{UserID: userID, ExpiresAt: s.now().Unix()})
}

// Revoke revokes one session of a user. It reports false if the user has no such active session.
func (s *Sessions) Revoke(ctx context.Context, userID, id string) (bool, error) {
	n, err := s.st.RevokeSession(ctx, db.RevokeSessionParams{RevokedAt: s.at(), ID: id, UserID: userID})
	return n > 0, err
}

// RevokeAllExcept revokes every session of a user except keep ("" revokes all).
func (s *Sessions) RevokeAllExcept(ctx context.Context, userID, keep string) error {
	return s.revokeUser(ctx, s.st.Queries, userID, keep)
}

func (s *Sessions) revokeUser(ctx context.Context, q *db.Queries, userID, keep string) error {
	return q.RevokeUserSessions(ctx, db.RevokeUserSessionsParams{RevokedAt: s.at(), UserID: userID, KeepID: keep})
}

func (s *Sessions) at() sql.NullInt64 { return sql.NullInt64{Int64: s.now().Unix(), Valid: true} }

// Prune deletes rotated-token hashes older than the refresh lifetime (called by the scheduler).
func (s *Sessions) Prune(ctx context.Context) error {
	return s.st.PruneUsedRefresh(ctx, s.now().Add(-rememberedTTL).Unix())
}

// SetNowForTests replaces the clock (sessions and token expiry). Test-only.
func (s *Sessions) SetNowForTests(now func() time.Time) {
	s.now = now
	s.tokens.now = now
}

// Valid reports whether the session id is live: not revoked, not expired, and its user is active.
func (s *Sessions) Valid(ctx context.Context, id string) bool {
	_, err := s.st.GetLiveSession(ctx, db.GetLiveSessionParams{ID: id, Now: s.now().Unix()})
	return err == nil
}
