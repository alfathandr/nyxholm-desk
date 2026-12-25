package server

import (
	"net/http"
	"strings"
	"testing"
)

// Hermes `trading.api` actions for routes owned by the gateway (events, Exness accounts, AI router,
// WA recipients) must be served by the gateway handlers, not proxied to the engine (which answers 404).
func TestHermesTradingAPIRoutesGatewayOwnedEndpointsInternally(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)
	fe := &fakeEngine{}
	h.feat.Trading = newFakeEngine(t, fe)

	acct := h.do("POST", "/v1/trading/accounts", map[string]any{"alias": "Utama", "accountId": "1234-5678-4821", "apiKey": "KEY-SECRET-1", "apiSecret": "SEC-SECRET-2", "mode": "real"}, hdr)
	if acct.status != http.StatusCreated {
		t.Fatalf("create account %d %s", acct.status, acct.body)
	}
	grant := h.do("POST", "/v1/auth/stepup/begin?allowTrusted=true", nil, hdr)
	hdr["X-StepUp"] = grant.json(t)["token"].(string)
	prof := h.do("POST", "/v1/hermes/profiles", map[string]any{
		"name": "Investment Desk", "slug": "investment-desk", "baseUrl": "http://127.0.0.1:8642",
		"apiKey": "k2", "allowPrivate": true, "modules": []string{"trading"},
	}, hdr)
	if prof.status != http.StatusCreated && prof.status != http.StatusOK {
		t.Fatalf("create profile %d %s", prof.status, prof.body)
	}
	id := prof.json(t)["id"].(string)

	for _, p := range []string{"/v1/trading/events", "/v1/trading/accounts", "/v1/trading/ai-router/config", "/v1/trading/notifications/recipients"} {
		r := h.do("POST", "/v1/hermes/profiles/"+id+"/module-actions", map[string]any{
			"module": "trading", "action": "api", "params": map[string]any{"method": "GET", "path": p},
		}, hdr)
		body := string(r.body)
		if r.status != http.StatusOK || !strings.Contains(body, "GET "+p+` -\u003e HTTP 200`) {
			t.Fatalf("%s via action: %d %s", p, r.status, body)
		}
		if strings.Contains(body, "trading_upstream_error") {
			t.Fatalf("%s still proxied upstream: %s", p, body)
		}
		for _, bad := range []string{"KEY-SECRET-1", "SEC-SECRET-2", "123456784821", "1234-5678-4821"} {
			if strings.Contains(body, bad) {
				t.Fatalf("%s leaks %q: %s", p, bad, body)
			}
		}
	}
	fe.mu.Lock()
	for _, c := range fe.calls {
		if strings.HasPrefix(c, "GET /v1/trading/events") || c == "GET /v1/trading/accounts" || strings.HasPrefix(c, "GET /v1/trading/ai-router") {
			t.Fatalf("gateway-owned route reached the engine: %s", c)
		}
	}
	fe.mu.Unlock()

	// MCP token admin stays out of Hermes reach.
	r := h.do("POST", "/v1/hermes/profiles/"+id+"/module-actions", map[string]any{
		"module": "trading", "action": "api", "params": map[string]any{"method": "GET", "path": "/v1/trading/mcp/tokens"},
	}, hdr)
	if r.status != http.StatusForbidden {
		t.Fatalf("mcp admin via action: expected 403, got %d %s", r.status, r.body)
	}
}
