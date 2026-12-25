package middleware

import (
	"net/http"
	"strconv"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

// Limiter is an in-memory token bucket keyed by an arbitrary string.
type Limiter struct {
	mu      sync.Mutex
	rate    float64 // tokens per second
	burst   float64
	buckets map[string]*bucket
	now     func() time.Time
}

type bucket struct {
	tokens float64
	last   time.Time
}

// NewLimiter allows `burst` requests at once, refilling at perSecond.
func NewLimiter(perSecond float64, burst int) *Limiter {
	return &Limiter{rate: perSecond, burst: float64(burst), buckets: map[string]*bucket{}, now: time.Now}
}

// Allow consumes a token for key and reports remaining tokens and the wait until the next one.
func (l *Limiter) Allow(key string) (ok bool, remaining int, retryAfter time.Duration) {
	l.mu.Lock()
	defer l.mu.Unlock()
	now := l.now()
	b := l.buckets[key]
	if b == nil {
		b = &bucket{tokens: l.burst, last: now}
		l.buckets[key] = b
		if len(l.buckets) > 10_000 { // bound memory
			l.gc(now)
		}
	}
	b.tokens = min(l.burst, b.tokens+now.Sub(b.last).Seconds()*l.rate)
	b.last = now
	if b.tokens < 1 {
		return false, 0, time.Duration((1 - b.tokens) / l.rate * float64(time.Second))
	}
	b.tokens--
	return true, int(b.tokens), 0
}

func (l *Limiter) gc(now time.Time) {
	for k, b := range l.buckets {
		if now.Sub(b.last) > time.Duration(l.burst/l.rate*float64(time.Second))*2 {
			delete(l.buckets, k)
		}
	}
}

// RateLimit applies lim per client IP and sets RateLimit-* headers (blueprint §8.1).
func RateLimit(lim *Limiter, limit int) Middleware {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			ok, remaining, retry := lim.Allow(ClientIP(r))
			w.Header().Set("RateLimit-Limit", strconv.Itoa(limit))
			w.Header().Set("RateLimit-Remaining", strconv.Itoa(remaining))
			if !ok {
				secs := int(retry.Seconds()) + 1
				w.Header().Set("Retry-After", strconv.Itoa(secs))
				w.Header().Set("RateLimit-Reset", strconv.Itoa(secs))
				problem.Write(w, r, http.StatusTooManyRequests, problem.CodeRateLimited, "Too Many Requests")
				return
			}
			next.ServeHTTP(w, r)
		})
	}
}
