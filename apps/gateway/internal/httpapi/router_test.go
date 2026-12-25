package httpapi

import (
	"encoding/json"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/config"
)

func testRouter(v1 http.Handler) http.Handler {
	origin, _ := url.Parse("https://app.alfathandr.tech")
	return NewRouter(Deps{Config: &config.Config{AppOrigin: origin}, Log: slog.New(slog.DiscardHandler), V1: v1})
}

func serve(h http.Handler, method, path string, hdr map[string]string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, strings.NewReader("{}"))
	for k, v := range hdr {
		r.Header.Set(k, v)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	return w
}

func TestHealthzIsPublicAndDataFree(t *testing.T) {
	w := serve(testRouter(nil), http.MethodGet, "/healthz", nil)
	if w.Code != 200 || w.Body.String() != `{"status":"ok"}` || w.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("healthz: %d %q %v", w.Code, w.Body.String(), w.Header())
	}
	if w.Header().Get("X-Request-Id") == "" || w.Header().Get("X-Content-Type-Options") != "nosniff" {
		t.Fatal("middleware chain must wrap every route")
	}
}

func TestDenyByDefault(t *testing.T) {
	h := testRouter(nil)
	for _, path := range []string{"/", "/v1/vault/bundle", "/debug/pprof/", "/metrics", "/hooks/gmail"} {
		w := serve(h, http.MethodGet, path, nil)
		if w.Code != 404 || w.Header().Get("Content-Type") != "application/problem+json" {
			t.Fatalf("%s: %d %s", path, w.Code, w.Header().Get("Content-Type"))
		}
		var p map[string]any
		if err := json.Unmarshal(w.Body.Bytes(), &p); err != nil || p["code"] != "not_found" || p["requestId"] == "" {
			t.Fatalf("%s: bad problem %s", path, w.Body.String())
		}
	}
}

func TestHealthzRejectsNonGET(t *testing.T) {
	w := serve(testRouter(nil), http.MethodDelete, "/healthz", map[string]string{"Origin": "https://app.alfathandr.tech"})
	if w.Code != 405 || w.Header().Get("Allow") == "" {
		t.Fatalf("got %d", w.Code)
	}
}

func TestV1IsMountedAndProtectedFromCrossOriginWrites(t *testing.T) {
	v1 := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) })
	h := testRouter(v1)
	if w := serve(h, http.MethodPost, "/v1/anything", map[string]string{"Origin": "https://evil.example"}); w.Code != 403 {
		t.Fatalf("cross-origin write must be denied, got %d", w.Code)
	}
	if w := serve(h, http.MethodPost, "/v1/anything", map[string]string{"Origin": "https://app.alfathandr.tech"}); w.Code != 204 {
		t.Fatalf("same-origin write must pass, got %d", w.Code)
	}
}

func TestRouterAcceptsConfiguredExtraOrigins(t *testing.T) {
	app, _ := url.Parse("https://app.alfathandr.tech")
	v1 := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) })
	h := NewRouter(Deps{
		Config: &config.Config{AppOrigin: app, ExtraOrigins: []string{"https://alt.example.com"}},
		Log:    slog.New(slog.DiscardHandler), V1: v1,
	})
	for origin, want := range map[string]int{"https://alt.example.com": 204, "https://app.alfathandr.tech": 204, "https://evil.example": 403} {
		if w := serve(h, http.MethodPost, "/v1/anything", map[string]string{"Origin": origin}); w.Code != want {
			t.Fatalf("%s: got %d want %d", origin, w.Code, want)
		}
	}
}

func TestPanicBecomesGeneric500(t *testing.T) {
	h := testRouter(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { panic("secret=rahasia") }))
	w := serve(h, http.MethodGet, "/v1/x", nil)
	if w.Code != 500 || strings.Contains(w.Body.String(), "rahasia") {
		t.Fatalf("got %d %s", w.Code, w.Body.String())
	}
}
