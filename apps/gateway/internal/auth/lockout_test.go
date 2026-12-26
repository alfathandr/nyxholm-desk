package auth

import (
	"context"
	"sync"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/pgtest"
)

func memStore(t *testing.T) *store.Store {
	t.Helper()
	st, err := store.Open(context.Background(), pgtest.URL(t))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	return st
}

func TestLockoutExponentialBackoff(t *testing.T) {
	ctx := context.Background()
	l := NewLockout(memStore(t))
	now := time.Unix(10_000, 0)
	l.now = func() time.Time { return now }

	for i := 1; i <= 4; i++ {
		n, until, err := l.Fail(ctx, "ip:1", l.Threshold)
		if err != nil || n != i || !until.IsZero() && until.Unix() != 0 {
			t.Fatalf("failure %d should not lock: n=%d until=%v err=%v", i, n, until, err)
		}
		if locked, _, _ := l.Check(ctx, "ip:1"); locked {
			t.Fatalf("locked too early after %d failures", i)
		}
	}
	want := []time.Duration{30 * time.Second, time.Minute, 2 * time.Minute}
	for i, d := range want {
		n, until, _ := l.Fail(ctx, "ip:1", l.Threshold)
		if n != 5+i || until.Sub(now) != d {
			t.Fatalf("failure %d: want lock %v, got n=%d lock=%v", 5+i, d, n, until.Sub(now))
		}
		if locked, _, _ := l.Check(ctx, "ip:1"); !locked {
			t.Fatal("must be locked")
		}
	}
}

func TestLockoutCapsClearsAndIsolatesKeys(t *testing.T) {
	ctx := context.Background()
	l := NewLockout(memStore(t))
	now := time.Unix(10_000, 0)
	l.now = func() time.Time { return now }
	var last time.Duration
	for i := 0; i < 30; i++ {
		_, until, _ := l.Fail(ctx, "a", l.Threshold)
		last = until.Sub(now)
	}
	if last != time.Hour {
		t.Fatalf("lock must cap at 1h, got %v", last)
	}
	if locked, _, _ := l.Check(ctx, "b"); locked {
		t.Fatal("keys are independent")
	}
	now = now.Add(2 * time.Hour)
	if locked, _, _ := l.Check(ctx, "a"); locked {
		t.Fatal("lock must expire")
	}
	_ = l.Success(ctx, "a")
	if n, _, _ := l.Fail(ctx, "a", l.Threshold); n != 1 {
		t.Fatalf("success must reset the counter, got %d", n)
	}
}

func TestLockoutOldFailuresExpire(t *testing.T) {
	ctx := context.Background()
	l := NewLockout(memStore(t))
	now := time.Unix(10_000, 0)
	l.now = func() time.Time { return now }
	for i := 0; i < 4; i++ {
		_, _, _ = l.Fail(ctx, "a", l.Threshold)
	}
	now = now.Add(25 * time.Hour)
	if n, _, _ := l.Fail(ctx, "a", l.Threshold); n != 1 {
		t.Fatalf("failures older than 24h must not count, got %d", n)
	}
}

func TestFailuresThatArriveTogetherAllCount(t *testing.T) {
	ctx := context.Background()
	l := NewLockout(memStore(t))
	var wg sync.WaitGroup
	for range 12 {
		wg.Go(func() {
			if _, _, err := l.Fail(ctx, "ip:1", l.Threshold); err != nil {
				t.Error(err)
			}
		})
	}
	wg.Wait()
	if n, _, _ := l.Fail(ctx, "ip:1", l.Threshold); n != 13 {
		t.Fatalf("failures = %d, want 13", n)
	}
}
