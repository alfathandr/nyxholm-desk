// Package middleware contains the gateway's HTTP middleware: request id, panic recovery,
// security headers, body limits, CSRF/origin checks, rate limiting and access logging.
package middleware

import (
	"crypto/rand"
	"encoding/hex"
	"log/slog"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/requestctx"
)

// Middleware wraps a handler.
type Middleware func(http.Handler) http.Handler

// Chain applies mws so that mws[0] is the outermost.
func Chain(h http.Handler, mws ...Middleware) http.Handler {
	for i := len(mws) - 1; i >= 0; i-- {
		h = mws[i](h)
	}
	return h
}

// RequestID assigns a random id to every request and echoes it in X-Request-Id.
func RequestID() Middleware {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			var b [8]byte
			_, _ = rand.Read(b[:])
			id := hex.EncodeToString(b[:])
			w.Header().Set("X-Request-Id", id)
			next.ServeHTTP(w, r.WithContext(requestctx.WithRequestID(r.Context(), id)))
		})
	}
}

// statusWriter records the response status for logging.
type statusWriter struct {
	http.ResponseWriter
	status int
	wrote  bool
}

func (s *statusWriter) WriteHeader(c int) {
	if !s.wrote {
		s.status, s.wrote = c, true
	}
	s.ResponseWriter.WriteHeader(c)
}
func (s *statusWriter) Write(b []byte) (int, error) {
	if !s.wrote {
		s.status, s.wrote = http.StatusOK, true
	}
	return s.ResponseWriter.Write(b)
}
func (s *statusWriter) Unwrap() http.ResponseWriter { return s.ResponseWriter }

// Recover turns panics into a generic 500 (blueprint A10). Details only go to the log.
func Recover(log *slog.Logger) Middleware {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			defer func() {
				if rec := recover(); rec != nil {
					if rec == http.ErrAbortHandler { //nolint:errorlint // sentinel compared by identity per net/http docs
						panic(rec)
					}
					log.Error("panic recovered", "request_id", requestctx.RequestID(r.Context()), "panic", rec)
					problem.Internal(w, r)
				}
			}()
			next.ServeHTTP(w, r)
		})
	}
}

// AccessLog logs method, path (never the query), status and duration.
func AccessLog(log *slog.Logger) Middleware {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			start := time.Now()
			sw := &statusWriter{ResponseWriter: w, status: http.StatusOK}
			next.ServeHTTP(sw, r)
			log.Info("request",
				"request_id", requestctx.RequestID(r.Context()),
				"method", r.Method,
				"path", r.URL.Path,
				"status", sw.status,
				"duration_ms", time.Since(start).Milliseconds(),
			)
		})
	}
}

// SecurityHeaders sets API response headers (blueprint §10.2 A02).
func SecurityHeaders() Middleware {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			h := w.Header()
			h.Set("Cache-Control", "no-store") // API responses carry tokens and personal data: never cached
			h.Set("X-Content-Type-Options", "nosniff")
			h.Set("Referrer-Policy", "no-referrer")
			h.Set("Cross-Origin-Resource-Policy", "same-origin")
			h.Set("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
			h.Set("X-Frame-Options", "DENY")
			h.Set("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
			h.Set("X-Robots-Tag", "noindex, nofollow")
			if r.Header.Get("X-Forwarded-Proto") == "https" || r.TLS != nil {
				h.Set("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
			}
			next.ServeHTTP(w, r)
		})
	}
}

// MaxBody caps request bodies (blueprint A10). Larger bodies fail with 413 when read.
func MaxBody(n int64) Middleware { return MaxBodyFunc(func(*http.Request) int64 { return n }) }

// MaxBodyFunc is MaxBody with a per-request limit (e.g. the vault bundle route allows more).
func MaxBodyFunc(limit func(*http.Request) int64) Middleware {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			n := limit(r)
			if r.ContentLength > n {
				problem.Write(w, r, http.StatusRequestEntityTooLarge, problem.CodeTooLarge, "Payload Too Large")
				return
			}
			r.Body = http.MaxBytesReader(w, r.Body, n)
			next.ServeHTTP(w, r)
		})
	}
}

// CrossOrigin rejects cross-site state-changing requests (CSRF defence in depth on top of SameSite=Strict).
// The Origin header must equal appOrigin or one of extraOrigins exactly ("https://host[:port]").
// Paths matched by exempt (signature-verified webhooks) are skipped.
func CrossOrigin(appOrigin *url.URL, extraOrigins []string, exempt func(path string) bool) Middleware {
	want := appOrigin.Scheme + "://" + appOrigin.Host
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			switch r.Method {
			case http.MethodGet, http.MethodHead, http.MethodOptions:
				next.ServeHTTP(w, r)
				return
			}
			if exempt != nil && exempt(r.URL.Path) {
				next.ServeHTTP(w, r)
				return
			}
			origin := r.Header.Get("Origin")
			site := r.Header.Get("Sec-Fetch-Site")
			ok := false
			switch {
			case origin != "":
				ok = origin == want || slices.Contains(extraOrigins, origin)
			case site != "":
				ok = site == "same-origin" || site == "none"
			}
			if site != "" && site != "same-origin" && site != "none" {
				ok = false
			}
			if !ok {
				problem.Write(w, r, http.StatusForbidden, problem.CodeCrossOrigin, "Cross-origin request denied")
				return
			}
			next.ServeHTTP(w, r)
		})
	}
}

// ClientIP returns the client address. Behind Cloudflare it uses CF-Connecting-IP; the gateway is only
// reachable through the tunnel, so the header cannot be supplied by an arbitrary client.
func ClientIP(r *http.Request) string {
	if v := strings.TrimSpace(r.Header.Get("CF-Connecting-IP")); v != "" {
		return v
	}
	host := r.RemoteAddr
	if i := strings.LastIndex(host, ":"); i > 0 {
		host = host[:i]
	}
	return strings.Trim(host, "[]")
}
