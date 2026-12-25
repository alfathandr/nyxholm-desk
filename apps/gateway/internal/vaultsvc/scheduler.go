package vaultsvc

import (
	"context"
	"log/slog"
	"sync"
	"time"
)

// Scheduler backs up the vault to R2: shortly after a change (debounce 10 minutes) and at least once a
// day from 02:00 WIB (blueprint §8.4).
type Scheduler struct {
	svc      *Service
	log      *slog.Logger
	debounce time.Duration

	mu        sync.Mutex
	dirtyAt   time.Time
	lastDaily string
}

// NewScheduler returns a Scheduler.
func NewScheduler(svc *Service, log *slog.Logger) *Scheduler {
	return &Scheduler{svc: svc, log: log, debounce: 10 * time.Minute}
}

// NotifyWrite records that the bundle changed.
func (s *Scheduler) NotifyWrite(now time.Time) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.dirtyAt.IsZero() {
		s.dirtyAt = now
	}
}

// Tick performs due work for time now. It is exported for tests; Run calls it every 30 seconds.
func (s *Scheduler) Tick(ctx context.Context, now time.Time) {
	s.mu.Lock()
	dueDebounce := !s.dirtyAt.IsZero() && now.Sub(s.dirtyAt) >= s.debounce
	today := DailyKey(now)
	dueDaily := now.In(WIB).Hour() >= 2 && s.lastDaily != today
	s.mu.Unlock()
	if !dueDebounce && !dueDaily {
		return
	}
	_, _, err := s.svc.Backup(ctx, false)
	if err != nil {
		if err != ErrNotLinked && err != ErrNotFound && err != ErrNoBackup {
			s.log.Error("scheduled vault backup failed", "err", err)
		}
		return // keep dirty so the next tick retries
	}
	s.mu.Lock()
	s.dirtyAt = time.Time{}
	s.lastDaily = today
	s.mu.Unlock()
}

// Run ticks until ctx is cancelled.
func (s *Scheduler) Run(ctx context.Context) {
	t := time.NewTicker(30 * time.Second)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case now := <-t.C:
			s.Tick(ctx, now)
		}
	}
}
