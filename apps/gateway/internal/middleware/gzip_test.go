package middleware

import (
	"compress/gzip"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestCompressGzipJSONAndSkipSSE(t *testing.T) {
	t.Run("compresses application/json", func(t *testing.T) {
		payload := `{"ok":true,"data":"` + strings.Repeat("nyxholm", 100) + `"}`
		h := Compress()(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
			_, _ = w.Write([]byte(payload))
		}))
		req := httptest.NewRequest(http.MethodGet, "/v1/trading/candles", nil)
		req.Header.Set("Accept-Encoding", "gzip, br")
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)

		if got := rec.Header().Get("Content-Encoding"); got != "gzip" {
			t.Fatalf("Content-Encoding = %q, want gzip", got)
		}
		if rec.Body.Len() >= len(payload) {
			t.Fatalf("expected compressed payload smaller than %d, got %d", len(payload), rec.Body.Len())
		}
		gr, err := gzip.NewReader(rec.Body)
		if err != nil {
			t.Fatalf("gzip.NewReader: %v", err)
		}
		defer func() { _ = gr.Close() }()
		plain, err := io.ReadAll(gr)
		if err != nil {
			t.Fatalf("ReadAll: %v", err)
		}
		if string(plain) != payload {
			t.Fatalf("decoded payload mismatch")
		}
	})

	t.Run("skips text/event-stream", func(t *testing.T) {
		h := Compress()(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: hi\n\n"))
			w.(http.Flusher).Flush()
		}))
		req := httptest.NewRequest(http.MethodPost, "/v1/trading/chat/stream", nil)
		req.Header.Set("Accept-Encoding", "gzip")
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)

		if got := rec.Header().Get("Content-Encoding"); got != "" {
			t.Fatalf("SSE should not be compressed, got Content-Encoding=%q", got)
		}
		if rec.Body.String() != "data: hi\n\n" {
			t.Fatalf("unexpected SSE body %q", rec.Body.String())
		}
	})
}
