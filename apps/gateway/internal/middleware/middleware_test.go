package middleware

import (
	"bytes"
	"encoding/json"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"
)

var appOrigin, _ = url.Parse("https://app.alfathandr.tech")

func ok() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) })
}

func do(h http.Handler, method, path string, hdr map[string]string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, strings.NewReader("{}"))
	for k, v := range hdr {
		r.Header.Set(k, v)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	return w
}

func TestRequestIDAndRecover(t *testing.T) {
	var logs bytes.Buffer
	log := slog.New(slog.NewJSONHandler(&logs, nil))
	boom := http.HandlerFunc(func(http.ResponseWriter, *http.Request) { panic("db password=hunter2") })
	w := do(Chain(boom, RequestID(), Recover(log)), "GET", "/x", nil)

	if w.Code != 500 {
		t.Fatalf("status %d", w.Code)
	}
	var p map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &p)
	if p["code"] != "internal_error" || p["requestId"] == "" || p["requestId"] != w.Header().Get("X-Request-Id") {
		t.Fatalf("problem: %v", p)
	}
	if strings.Contains(w.Body.String(), "hunter2") || strings.Contains(w.Body.String(), "panic") {
		t.Fatal("panic detail must not reach the client")
	}
	if !strings.Contains(logs.String(), "panic recovered") {
		t.Fatal("panic must be logged")
	}
}

func TestRecoverRepanicsOnAbortHandler(t *testing.T) {
	h := Chain(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { panic(http.ErrAbortHandler) }), Recover(slog.Default()))
	defer func() {
		if recover() != http.ErrAbortHandler {
			t.Fatal("ErrAbortHandler must propagate")
		}
	}()
	do(h, "GET", "/", nil)
}

func TestSecurityHeaders(t *testing.T) {
	w := do(SecurityHeaders()(ok()), "GET", "/", map[string]string{"X-Forwarded-Proto": "https"})
	for k, v := range map[string]string{
		"X-Content-Type-Options":       "nosniff",
		"Referrer-Policy":              "no-referrer",
		"Content-Security-Policy":      "default-src 'none'; frame-ancestors 'none'",
		"Strict-Transport-Security":    "max-age=31536000; includeSubDomains",
		"Cross-Origin-Resource-Policy": "same-origin",
	} {
		if w.Header().Get(k) != v {
			t.Errorf("%s = %q, want %q", k, w.Header().Get(k), v)
		}
	}
}

func TestMaxBody(t *testing.T) {
	h := MaxBody(4)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		buf := make([]byte, 100)
		if _, err := r.Body.Read(buf); err != nil && err.Error() != "EOF" {
			w.WriteHeader(http.StatusRequestEntityTooLarge)
			return
		}
		w.WriteHeader(http.StatusNoContent)
	}))
	r := httptest.NewRequest("POST", "/", strings.NewReader("12345678"))
	r.ContentLength = 8
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 413 {
		t.Fatalf("declared oversize: %d", w.Code)
	}
	r = httptest.NewRequest("POST", "/", strings.NewReader("12345678"))
	r.ContentLength = -1
	w = httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 413 {
		t.Fatalf("streamed oversize: %d", w.Code)
	}
	if w = do(h, "POST", "/", nil); w.Code != 204 {
		t.Fatalf("small body: %d", w.Code)
	}
}

func TestCrossOrigin(t *testing.T) {
	h := CrossOrigin(appOrigin, nil)(ok())
	cases := []struct {
		name   string
		method string
		path   string
		hdr    map[string]string
		want   int
	}{
		{"GET needs no origin", "GET", "/v1/x", nil, 204},
		{"POST same origin header", "POST", "/v1/x", map[string]string{"Origin": "https://app.alfathandr.tech"}, 204},
		{"POST foreign origin", "POST", "/v1/x", map[string]string{"Origin": "https://evil.example"}, 403},
		{"POST sec-fetch same-origin", "POST", "/v1/x", map[string]string{"Sec-Fetch-Site": "same-origin"}, 204},
		{"POST sec-fetch cross-site", "POST", "/v1/x", map[string]string{"Sec-Fetch-Site": "cross-site"}, 403},
		{"POST same-site sibling", "POST", "/v1/x", map[string]string{"Sec-Fetch-Site": "same-site"}, 403},
		{"POST origin ok but fetch-site cross", "POST", "/v1/x", map[string]string{"Origin": "https://app.alfathandr.tech", "Sec-Fetch-Site": "cross-site"}, 403},
		{"POST with no signals", "DELETE", "/v1/x", nil, 403},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if w := do(h, c.method, c.path, c.hdr); w.Code != c.want {
				t.Fatalf("got %d want %d", w.Code, c.want)
			}
		})
	}
}

func TestCrossOriginExtraOrigins(t *testing.T) {
	h := CrossOrigin(appOrigin, []string{"https://alt.example.com", "https://alt.example.com:8443"})(ok())
	cases := []struct {
		name string
		hdr  map[string]string
		want int
	}{
		{"app origin still accepted", map[string]string{"Origin": "https://app.alfathandr.tech"}, 204},
		{"listed origin", map[string]string{"Origin": "https://alt.example.com", "Sec-Fetch-Site": "same-origin"}, 204},
		{"listed origin with port", map[string]string{"Origin": "https://alt.example.com:8443"}, 204},
		{"unlisted origin", map[string]string{"Origin": "https://evil.example"}, 403},
		{"unlisted port", map[string]string{"Origin": "https://alt.example.com:9443"}, 403},
		{"http variant", map[string]string{"Origin": "http://alt.example.com"}, 403},
		{"subdomain", map[string]string{"Origin": "https://x.alt.example.com"}, 403},
		{"suffix lookalike", map[string]string{"Origin": "https://alt.example.com.evil.example"}, 403},
		{"null origin", map[string]string{"Origin": "null"}, 403},
		{"listed origin but fetch-site cross", map[string]string{"Origin": "https://alt.example.com", "Sec-Fetch-Site": "cross-site"}, 403},
		{"no signals", nil, 403},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if w := do(h, "POST", "/v1/x", c.hdr); w.Code != c.want {
				t.Fatalf("got %d want %d", w.Code, c.want)
			}
		})
	}
}

func TestLimiterRefillsAndLimits(t *testing.T) {
	now := time.Unix(1000, 0)
	l := NewLimiter(1, 2)
	l.now = func() time.Time { return now }
	for i := 0; i < 2; i++ {
		if ok, _, _ := l.Allow("a"); !ok {
			t.Fatalf("burst request %d denied", i)
		}
	}
	ok, _, retry := l.Allow("a")
	if ok || retry <= 0 || retry > time.Second {
		t.Fatalf("third must be denied with retry<=1s, got ok=%v retry=%v", ok, retry)
	}
	if ok, _, _ := l.Allow("b"); !ok {
		t.Fatal("other keys are independent")
	}
	now = now.Add(1100 * time.Millisecond)
	if ok, _, _ := l.Allow("a"); !ok {
		t.Fatal("token must refill")
	}
}

func TestRateLimitMiddlewareHeaders(t *testing.T) {
	h := RateLimit(NewLimiter(0.001, 1), 1)(ok())
	h1 := map[string]string{"CF-Connecting-IP": "203.0.113.9"}
	if w := do(h, "GET", "/", h1); w.Code != 204 || w.Header().Get("RateLimit-Limit") != "1" {
		t.Fatalf("first: %d %v", w.Code, w.Header())
	}
	w := do(h, "GET", "/", h1)
	if w.Code != 429 || w.Header().Get("Retry-After") == "" {
		t.Fatalf("second must be 429 with Retry-After: %d %v", w.Code, w.Header())
	}
	if w := do(h, "GET", "/", map[string]string{"CF-Connecting-IP": "203.0.113.10"}); w.Code != 204 {
		t.Fatal("another client is not limited")
	}
}

func TestAccessLogOmitsQueryAndSecrets(t *testing.T) {
	var logs bytes.Buffer
	log := slog.New(slog.NewJSONHandler(&logs, nil))
	do(Chain(ok(), RequestID(), AccessLog(log)), "GET", "/v1/trading/ws?code=SECRETCODE&state=s", nil)
	out := logs.String()
	if strings.Contains(out, "SECRETCODE") || !strings.Contains(out, "/v1/trading/ws") || !strings.Contains(out, `"status":204`) {
		t.Fatalf("log: %s", out)
	}
}

func TestClientIP(t *testing.T) {
	r := httptest.NewRequest("GET", "/", nil)
	r.RemoteAddr = "10.0.0.5:4444"
	if ClientIP(r) != "10.0.0.5" {
		t.Fatal(ClientIP(r))
	}
	r.RemoteAddr = "[::1]:4444"
	if ClientIP(r) != "::1" {
		t.Fatal(ClientIP(r))
	}
	r.Header.Set("CF-Connecting-IP", " 198.51.100.7 ")
	if ClientIP(r) != "198.51.100.7" {
		t.Fatal(ClientIP(r))
	}
	r.Header.Set("CF-Connecting-IP", "not-an-ip\r\nforged")
	if ClientIP(r) != "::1" {
		t.Fatalf("malformed CF-Connecting-IP must fall back to RemoteAddr, got %q", ClientIP(r))
	}
}
