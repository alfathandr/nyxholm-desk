package tradingx

import (
	"net/http"
	"testing"
)

func TestInternalBridgeAllowedMethods(t *testing.T) {
	cases := []struct {
		method, path string
		want         bool
	}{
		{http.MethodGet, "/internal/trading/ai-router/config", true},
		{http.MethodPut, "/internal/trading/ai-router/config", true},
		{http.MethodGet, "/internal/trading/fx", true},
		{http.MethodPut, "/internal/trading/fx", false},
		{http.MethodDelete, "/internal/trading/ai-router/config", false},
		{http.MethodPut, "/internal/trading/events", false},
		{http.MethodGet, "/internal/trading/events", true},
		{http.MethodGet, "/internal/trading/accounts/active/credentials", true},
		{http.MethodPost, "/internal/trading/ai/advise", true},
		{http.MethodGet, "/internal/trading/ai/advise", false},
	}
	for _, c := range cases {
		if got := internalBridgeAllowed(c.method, c.path); got != c.want {
			t.Errorf("%s %s: got %v want %v", c.method, c.path, got, c.want)
		}
	}
}
