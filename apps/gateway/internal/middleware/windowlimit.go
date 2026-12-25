package middleware

import (
	"sync"
	"time"
)

// WindowRule is one sliding-window cap: at most Max hits per Window.
type WindowRule struct {
	Max    int
	Window time.Duration
}

// WindowLimiter is an in-memory sliding-window counter keyed by an arbitrary string. Every rule must pass
// for a hit to be admitted. A rejected hit is not recorded, so the caller can retry once Retry-After has passed.
type WindowLimiter struct {
	mu    sync.Mutex
	rules []WindowRule
	hits  map[string][]time.Time
	now   func() time.Time
}

// NewWindowLimiter builds a limiter that enforces every rule at once (for example 10 per minute and 60 per hour).
func NewWindowLimiter(rules ...WindowRule) *WindowLimiter {
	return &WindowLimiter{rules: rules, hits: map[string][]time.Time{}, now: time.Now}
}

// SetClock replaces the time source (tests).
func (l *WindowLimiter) SetClock(now func() time.Time) {
	l.mu.Lock()
	l.now = now
	l.mu.Unlock()
}

// Allow records a hit for key. When a rule is exhausted it returns false and the shortest wait after which
// the oldest hit of the exhausted rule leaves its window.
func (l *WindowLimiter) Allow(key string) (ok bool, retryAfter time.Duration) {
	l.mu.Lock()
	defer l.mu.Unlock()
	now := l.now()
	var longest time.Duration
	for _, r := range l.rules {
		if r.Window > longest {
			longest = r.Window
		}
	}
	kept := l.hits[key][:0:0]
	for _, t := range l.hits[key] {
		if now.Sub(t) < longest {
			kept = append(kept, t)
		}
	}
	for _, r := range l.rules {
		in := 0
		var oldest time.Time
		for _, t := range kept {
			if now.Sub(t) < r.Window {
				if in == 0 {
					oldest = t
				}
				in++
			}
		}
		if in >= r.Max {
			wait := r.Window - now.Sub(oldest)
			if wait < time.Second {
				wait = time.Second
			}
			l.hits[key] = kept
			return false, wait
		}
	}
	l.hits[key] = append(kept, now)
	if len(l.hits) > 10_000 { // bound memory
		for k, v := range l.hits {
			if len(v) == 0 || now.Sub(v[len(v)-1]) >= longest {
				delete(l.hits, k)
			}
		}
	}
	return true, 0
}
