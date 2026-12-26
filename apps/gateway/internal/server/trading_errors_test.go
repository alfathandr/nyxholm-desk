package server

import (
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/engines"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

// An engine that is off because the server is out of memory says so, instead of looking unreachable.
func TestMissingMemoryIsNamed(t *testing.T) {
	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodGet, "/v1/trading/status", nil)
	problem.Respond(slog.New(slog.DiscardHandler))(rec, req, mapTradingErr(fmt.Errorf("proxy: %w", engines.ErrNoMemory)))
	if rec.Code != http.StatusServiceUnavailable || !strings.Contains(rec.Body.String(), "engine_no_memory") {
		t.Fatalf("%d %s", rec.Code, rec.Body)
	}
}
