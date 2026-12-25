package server

import (
	"net/http"
	"strings"
	"testing"
)

// An engine running the env-configured account (realAccountConfigured=true) with an empty
// registry still shows that account, masked and read-only, without any credential.
func TestTradingAccountsListShowsEnvAccount(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)
	fe := &fakeEngine{envView: `{"gatewayAccountId":null,"accountKey":"env:123456784821","alias":null,"source":"env","accountIdMasked":"****4821","accountType":"standard","currency":"USD","leverage":2000,"mode":"real","connectionStatus":"connected","apiKey":"NEVER-1"}`}
	h.feat.Trading = newFakeEngine(t, fe)

	r := h.do("GET", "/v1/trading/accounts", nil, hdr)
	if r.status != http.StatusOK {
		t.Fatalf("list %d %s", r.status, r.body)
	}
	body := r.json(t)
	env, ok := body["envAccount"].(map[string]any)
	if !ok {
		t.Fatalf("envAccount missing: %s", r.body)
	}
	if env["accountIdMasked"] != "****4821" || env["readOnly"] != true || env["source"] != "env" || env["alias"] != "Akun environment" {
		t.Fatalf("env account view: %v", env)
	}
	for _, bad := range []string{"NEVER-1", "123456784821"} {
		if strings.Contains(string(r.body), bad) {
			t.Fatalf("list leaks %q: %s", bad, r.body)
		}
	}

	// Engine on demo_sim (no env account): envAccount is null, list still 200.
	fe.mu.Lock()
	fe.envView = ""
	fe.mu.Unlock()
	r = h.do("GET", "/v1/trading/accounts", nil, hdr)
	if r.status != http.StatusOK || r.json(t)["envAccount"] != nil {
		t.Fatalf("expected null envAccount: %d %s", r.status, r.body)
	}
}
