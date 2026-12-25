package status

import (
	"context"
	"testing"
	"time"
)

func TestRunAggregatesInParallelSortedAndTimestamps(t *testing.T) {
	s := New("1.0.0", "abc",
		Check{ID: "z", Run: func(context.Context) (string, string) { return OK, "" }},
		Check{ID: "a", Run: func(context.Context) (string, string) { time.Sleep(50 * time.Millisecond); return Degraded, "slow" }},
		Check{ID: "m", Run: func(context.Context) (string, string) { return Unconfigured, "not linked" }},
	)
	start := time.Now()
	got := s.Run(context.Background())
	if time.Since(start) > 120*time.Millisecond {
		t.Fatal("checks must run concurrently")
	}
	if len(got) != 3 || got[0].ID != "a" || got[1].ID != "m" || got[2].ID != "z" {
		t.Fatalf("sorted by id: %+v", got)
	}
	if got[0].Status != Degraded || got[0].Detail != "slow" || got[0].CheckedAt.IsZero() {
		t.Fatalf("a: %+v", got[0])
	}
	if s.Version != "1.0.0" || s.Build != "abc" {
		t.Fatal("metadata")
	}
}

func TestTimeoutAndPanicBecomeDownWithGenericDetail(t *testing.T) {
	s := New("v", "b",
		Check{ID: "hang", Run: func(ctx context.Context) (string, string) { <-time.After(time.Second); return OK, "" }},
		Check{ID: "boom", Run: func(context.Context) (string, string) { panic("token=secret") }},
	)
	s.Timeout = 50 * time.Millisecond
	got := s.Run(context.Background())
	byID := map[string]Component{}
	for _, c := range got {
		byID[c.ID] = c
	}
	if byID["hang"].Status != Down || byID["hang"].Detail != "timed out" {
		t.Fatalf("hang: %+v", byID["hang"])
	}
	if byID["boom"].Status != Down || byID["boom"].Detail != "check failed" {
		t.Fatalf("panic must not leak its message: %+v", byID["boom"])
	}
}
