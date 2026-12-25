package middleware

import (
	"testing"
	"time"
)

func TestWindowLimiterMinuteAndHour(t *testing.T) {
	now := time.Date(2026, 12, 13, 10, 0, 0, 0, time.UTC)
	l := NewWindowLimiter(WindowRule{Max: 3, Window: time.Minute}, WindowRule{Max: 5, Window: time.Hour})
	l.SetClock(func() time.Time { return now })

	for i := 0; i < 3; i++ {
		if ok, _ := l.Allow("a"); !ok {
			t.Fatalf("hit %d must pass", i)
		}
	}
	ok, wait := l.Allow("a")
	if ok || wait < 59*time.Second || wait > 61*time.Second {
		t.Fatalf("4th hit in a minute: ok=%v wait=%v", ok, wait)
	}
	// Another key is independent.
	if ok, _ := l.Allow("b"); !ok {
		t.Fatal("other key must pass")
	}
	// A refused hit is not recorded: after the minute passes, two more fit under the hourly cap of 5.
	now = now.Add(61 * time.Second)
	for i := 0; i < 2; i++ {
		if ok, _ := l.Allow("a"); !ok {
			t.Fatalf("after window hit %d must pass", i)
		}
	}
	ok, wait = l.Allow("a")
	if ok || wait < 58*time.Minute {
		t.Fatalf("hourly cap: ok=%v wait=%v", ok, wait)
	}
	now = now.Add(time.Hour)
	if ok, _ := l.Allow("a"); !ok {
		t.Fatal("hour window must reopen")
	}
}
