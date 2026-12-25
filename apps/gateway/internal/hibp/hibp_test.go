package hibp

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
)

func setup(t *testing.T, h http.HandlerFunc) (*Client, *atomic.Int32) {
	var hits atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { hits.Add(1); h(w, r) }))
	t.Cleanup(srv.Close)
	return New(srv.URL, egress.NewPolicy().AllowPrivateForTests().Client(2*time.Second)), &hits
}

func TestRangeForwardsOnlyThePrefixWithPaddingAndCaches(t *testing.T) {
	var path, pad string
	c, hits := setup(t, func(w http.ResponseWriter, r *http.Request) {
		path, pad = r.URL.Path, r.Header.Get("Add-Padding")
		_, _ = w.Write([]byte("1E4C9B93F3F0682250B6CF8331B7EE68FD8:3\r\n"))
	})
	body, err := c.Range(context.Background(), "5baa6")
	if err != nil || !strings.Contains(body, "1E4C9B93F3F0682250B6CF8331B7EE68FD8") {
		t.Fatalf("range: %q %v", body, err)
	}
	if path != "/range/5BAA6" || pad != "true" {
		t.Fatalf("only the upper-cased 5-char prefix may be sent, with padding: %q pad=%q", path, pad)
	}
	if _, err := c.Range(context.Background(), "5BAA6"); err != nil || hits.Load() != 1 {
		t.Fatalf("repeat must be served from cache (hits=%d)", hits.Load())
	}
	c.now = func() time.Time { return time.Now().Add(2 * time.Hour) }
	_, _ = c.Range(context.Background(), "5BAA6")
	if hits.Load() != 2 {
		t.Fatal("cache must expire")
	}
}

func TestRangeRejectsBadPrefixes(t *testing.T) {
	c, hits := setup(t, func(w http.ResponseWriter, _ *http.Request) {})
	for _, bad := range []string{"", "ABCD", "ABCDEF", "ZZZZZ", "5baa6/../x", "5BAA6?x=1"} {
		if _, err := c.Range(context.Background(), bad); !errors.Is(err, ErrPrefix) {
			t.Errorf("%q: %v", bad, err)
		}
	}
	if hits.Load() != 0 {
		t.Fatal("invalid prefixes must never reach upstream")
	}
}

func TestUpstreamFailuresAreGenericAndNotCached(t *testing.T) {
	fail := true
	c, hits := setup(t, func(w http.ResponseWriter, _ *http.Request) {
		if fail {
			w.WriteHeader(503)
			return
		}
		_, _ = w.Write([]byte("A:1"))
	})
	if _, err := c.Range(context.Background(), "ABCDE"); !errors.Is(err, ErrUpstream) {
		t.Fatalf("503: %v", err)
	}
	fail = false
	if body, err := c.Range(context.Background(), "ABCDE"); err != nil || body != "A:1" || hits.Load() != 2 {
		t.Fatalf("failures must not be cached: %q %v", body, err)
	}
	big, _ := setup(t, func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write(make([]byte, maxBody+10)) })
	if _, err := big.Range(context.Background(), "ABCDE"); !errors.Is(err, ErrUpstream) {
		t.Fatal("oversized upstream body must be rejected")
	}
	down := New("http://127.0.0.1:1", egress.NewPolicy().AllowPrivateForTests().Client(time.Second))
	if _, err := down.Range(context.Background(), "ABCDE"); !errors.Is(err, ErrUpstream) {
		t.Fatal("unreachable upstream")
	}
}
