package auth

import (
	"context"
	"database/sql"
	"errors"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

// Lockout implements "5 failed attempts => exponential delay" (blueprint §4.5).
type Lockout struct {
	st        *store.Store
	now       func() time.Time
	Threshold int // for one email or device
	Base      time.Duration
	Max       time.Duration
}

// NewLockout returns the default policy: lock after 5 failures, 30s doubling up to 1h.
func NewLockout(st *store.Store) *Lockout {
	return &Lockout{st: st, now: time.Now, Threshold: 5, Base: 30 * time.Second, Max: time.Hour}
}

// Check reports whether key is currently locked and until when.
func (l *Lockout) Check(ctx context.Context, key string) (bool, time.Time, error) {
	a, err := l.st.GetLoginAttempt(ctx, key)
	if errors.Is(err, sql.ErrNoRows) {
		return false, time.Time{}, nil
	}
	if err != nil {
		return false, time.Time{}, err
	}
	until := time.Unix(a.LockedUntil, 0)
	return l.now().Before(until), until, nil
}

// Fail records a failed attempt, locks key from threshold failures on, and returns the failure count and any lock deadline.
func (l *Lockout) Fail(ctx context.Context, key string, threshold int) (failures int, until time.Time, err error) {
	// Read and write in one transaction: failures that arrive together must all count.
	err = l.st.Tx(ctx, func(q *db.Queries) error {
		failures, until = 1, time.Time{}
		if a, err := q.GetLoginAttempt(ctx, key); err == nil {
			// Failures older than 24h no longer count.
			if l.now().Sub(time.Unix(a.UpdatedAt, 0)) < 24*time.Hour {
				failures = int(a.Failures) + 1
			}
		} else if !errors.Is(err, sql.ErrNoRows) {
			return err
		}
		if failures >= threshold {
			d := l.Base
			for i := threshold; i < failures && d < l.Max; i++ {
				d *= 2
			}
			d = min(d, l.Max)
			until = l.now().Add(d)
		}
		return q.UpsertLoginAttempt(ctx, db.UpsertLoginAttemptParams{
			Key: key, Failures: int64(failures), LockedUntil: until.Unix(), UpdatedAt: l.now().Unix(),
		})
	})
	return failures, until, err
}

// Success clears the counter.
func (l *Lockout) Success(ctx context.Context, key string) error {
	return l.st.ClearLoginAttempt(ctx, key)
}

// Prune deletes counters that no longer count.
func (l *Lockout) Prune(ctx context.Context) error {
	return l.st.PruneLoginAttempts(ctx, l.now().Add(-24*time.Hour).Unix())
}

// SetNowForTests replaces the clock. Test-only.
func (l *Lockout) SetNowForTests(now func() time.Time) { l.now = now }
