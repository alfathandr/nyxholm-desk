package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/exnessacct"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

type fakeEngine struct {
	mu        sync.Mutex
	active    []string
	calls     []string
	failDeact bool
	tests     []map[string]string
	failAct   bool
	onDeact   func()
	envView   string // GET /v1/trading/accounts/active body
}

func newFakeEngine(t *testing.T, fe *fakeEngine) *tradingx.Service {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fe.mu.Lock()
		defer fe.mu.Unlock()
		fe.calls = append(fe.calls, r.Method+" "+r.URL.Path)
		switch r.URL.Path {
		case "/v1/trading/accounts/deactivate":
			if fe.onDeact != nil {
				fe.onDeact()
			}
			if fe.failDeact {
				http.Error(w, `{"title":"boom","detail":"engine busy"}`, http.StatusInternalServerError)
				return
			}
			_, _ = w.Write([]byte(`{"ok":true}`))
		case "/v1/trading/accounts/test-connection":
			var req map[string]string
			_ = json.NewDecoder(r.Body).Decode(&req)
			fe.tests = append(fe.tests, req)
			_, _ = w.Write([]byte(`{"ok":true,"message":"connected","currency":"usd","leverage":2000,"balance":"100.5","equity":"101.0","detectedAccountType":"standard_cent","symbols":["XAUUSDc"],"specs":[{"symbol":"XAUUSDc","contractSize":100}]}`))
		case "/v1/trading/accounts/active":
			if r.Method == http.MethodGet {
				if fe.envView != "" {
					_, _ = w.Write([]byte(fe.envView))
				} else {
					_, _ = w.Write([]byte(`{"source":null,"accountKey":null}`))
				}
				return
			}
			var req map[string]string
			_ = json.NewDecoder(r.Body).Decode(&req)
			if fe.failAct {
				http.Error(w, `{"title":"boom"}`, http.StatusInternalServerError)
				return
			}
			fe.active = append(fe.active, req["gatewayAccountId"])
			_, _ = w.Write([]byte(`{"ok":true}`))
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(srv.Close)
	svc, err := tradingx.NewService(srv.URL, srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	return svc
}

func TestTradingAccountsAPI(t *testing.T) {
	h := newHarness(t)
	access := h.onboard()
	hdr := bearer(access)
	fe := &fakeEngine{}
	h.feat.Trading = newFakeEngine(t, fe)

	create := func(alias, number string) map[string]any {
		r := h.do("POST", "/v1/trading/accounts", map[string]any{"alias": alias, "accountId": number, "apiKey": "KEY-SECRET-1", "apiSecret": "SEC-SECRET-2", "mode": "real"}, hdr)
		if r.status != http.StatusCreated {
			t.Fatalf("create status=%d %s", r.status, r.body)
		}
		return r.json(t)
	}
	a := create("Utama", "1234-5678-4821")
	b := create("Kedua", "1234-5678-9932")
	idA, idB := a["id"].(string), b["id"].(string)

	list := h.do("GET", "/v1/trading/accounts", nil, hdr)
	if list.status != 200 {
		t.Fatalf("list %d %s", list.status, list.body)
	}
	for _, bad := range []string{"KEY-SECRET-1", "SEC-SECRET-2", "123456784821", "ealed"} {
		if strings.Contains(string(list.body), bad) {
			t.Fatalf("list leaks %q: %s", bad, list.body)
		}
	}
	if !strings.Contains(string(list.body), "••••4821") || !strings.Contains(string(list.body), "Utama") {
		t.Fatalf("list missing masked id/alias: %s", list.body)
	}

	if r := h.do("POST", "/v1/trading/accounts", map[string]any{"alias": "", "accountId": "1", "apiKey": "k", "apiSecret": "s"}, hdr); r.status != 400 {
		t.Fatalf("expected 400 got %d", r.status)
	}

	// test
	tr := h.do("POST", "/v1/trading/accounts/"+idA+"/test", nil, hdr)
	if tr.status != 200 {
		t.Fatalf("test %d %s", tr.status, tr.body)
	}
	if len(fe.tests) != 1 || fe.tests[0]["apiKey"] != "KEY-SECRET-1" || fe.tests[0]["apiSecret"] != "SEC-SECRET-2" || fe.tests[0]["accountId"] != "123456784821" {
		t.Fatalf("engine did not receive decrypted creds: %+v", fe.tests)
	}
	if strings.Contains(string(tr.body), "SECRET") {
		t.Fatalf("test response leaks secrets: %s", tr.body)
	}
	acc := tr.json(t)["account"].(map[string]any)
	if acc["currency"] != "USD" || acc["detectedAccountType"] != "standard_cent" || acc["lastTestStatus"] != "ok" || acc["leverage"].(float64) != 2000 || acc["specSyncedAt"].(float64) == 0 {
		t.Fatalf("test result not stored: %+v", acc)
	}

	// activate A then B: engine notified, only one active
	if r := h.do("POST", "/v1/trading/accounts/"+idA+"/activate", nil, hdr); r.status != 200 {
		t.Fatalf("activate %d %s", r.status, r.body)
	}
	if r := h.do("POST", "/v1/trading/accounts/"+idB+"/activate", nil, hdr); r.status != 200 {
		t.Fatalf("activate %d %s", r.status, r.body)
	}
	if len(fe.active) != 2 || fe.active[1] != idB {
		t.Fatalf("engine notify: %v", fe.active)
	}
	// engine failure: 502 and registry rolls back to B
	fe.failAct = true
	if r := h.do("POST", "/v1/trading/accounts/"+idA+"/activate", nil, hdr); r.status != http.StatusBadGateway {
		t.Fatalf("expected 502 got %d %s", r.status, r.body)
	}
	cur, err := h.feat.ExnessAcct.Active(h.own())
	if err != nil || cur.ID != idB {
		t.Fatalf("active not rolled back: %+v %v", cur, err)
	}

	// update keeps secrets when omitted
	if r := h.do("PUT", "/v1/trading/accounts/"+idA, map[string]any{"alias": "Utama baru", "accountId": "123456784821", "mode": "real"}, hdr); r.status != 200 {
		t.Fatalf("update %d %s", r.status, r.body)
	}
	if c, _ := h.feat.ExnessAcct.Credentials(h.own(), idA); c.APIKey != "KEY-SECRET-1" {
		t.Fatal("secret lost on update")
	}

	// engine unreachable on test -> 502
	h.feat.Trading, _ = tradingx.NewService("http://127.0.0.1:1", nil)
	if r := h.do("POST", "/v1/trading/accounts/"+idA+"/test", nil, hdr); r.status != http.StatusBadGateway {
		t.Fatalf("expected 502 got %d %s", r.status, r.body)
	}

	if r := h.do("DELETE", "/v1/trading/accounts/"+idA, nil, hdr); r.status != http.StatusNoContent {
		t.Fatalf("delete %d", r.status)
	}
	if r := h.do("DELETE", "/v1/trading/accounts/"+idA, nil, hdr); r.status != 404 {
		t.Fatalf("expected 404 got %d", r.status)
	}
	if r := h.do("GET", "/v1/trading/accounts", nil, nil); r.status != 401 {
		t.Fatalf("expected 401 without session, got %d", r.status)
	}
}

func TestTradingAccountEnableRoute(t *testing.T) {
	h := newHarness(t)
	access := h.onboard()
	hdr := bearer(access)
	fe := &fakeEngine{}
	h.feat.Trading = newFakeEngine(t, fe)

	r := h.do("POST", "/v1/trading/accounts", map[string]any{"alias": "Utama", "accountId": "123456784821", "apiKey": "KEY-1", "apiSecret": "SEC-1", "mode": "demo"}, hdr)
	if r.status != http.StatusCreated {
		t.Fatalf("create %d %s", r.status, r.body)
	}
	id := r.json(t)["id"].(string)
	if r := h.do("POST", "/v1/trading/accounts/"+id+"/activate", nil, hdr); r.status != 200 {
		t.Fatalf("activate %d %s", r.status, r.body)
	}

	// Missing or non-boolean body is rejected.
	if r := h.do("POST", "/v1/trading/accounts/"+id+"/enable", map[string]any{}, hdr); r.status != 400 {
		t.Fatalf("missing enabled: expected 400 got %d", r.status)
	}
	if r := h.do("POST", "/v1/trading/accounts/"+id+"/enable", map[string]any{"enabled": "no"}, hdr); r.status != 400 {
		t.Fatalf("string enabled: expected 400 got %d", r.status)
	}

	// Saving the active account with enabled=false would leave the engine attached to it: refused.
	if r := h.do("PUT", "/v1/trading/accounts/"+id, map[string]any{
		"alias": "Real", "platform": "mt5", "accountId": "123456784821", "mode": "demo", "enabled": false,
	}, hdr); r.status != 409 || r.json(t)["code"] != "account_active" {
		t.Fatalf("PUT enabled=false on the active account: %d %s", r.status, r.body)
	}
	if acc, err := h.feat.ExnessAcct.Active(h.own()); err != nil || acc.ID != id {
		t.Fatalf("the account must stay active: %v %v", acc.ID, err)
	}

	// Disabling the active account deactivates it.
	r = h.do("POST", "/v1/trading/accounts/"+id+"/enable", map[string]any{"enabled": false}, hdr)
	if r.status != 200 {
		t.Fatalf("disable %d %s", r.status, r.body)
	}
	acc := r.json(t)
	if acc["enabled"] != false || acc["isActive"] != false {
		t.Fatalf("disable result: %+v", acc)
	}
	if _, err := h.feat.ExnessAcct.Active(h.own()); !errors.Is(err, exnessacct.ErrNotFound) {
		t.Fatalf("expected no active account, got %v", err)
	}

	// Re-enabling does not activate it; activation is a separate step.
	r = h.do("POST", "/v1/trading/accounts/"+id+"/enable", map[string]any{"enabled": true}, hdr)
	if r.status != 200 || r.json(t)["enabled"] != true || r.json(t)["isActive"] != false {
		t.Fatalf("enable %d %s", r.status, r.body)
	}

	if r := h.do("POST", "/v1/trading/accounts/nope/enable", map[string]any{"enabled": true}, hdr); r.status != 404 {
		t.Fatalf("unknown id: expected 404 got %d", r.status)
	}
	if r := h.do("POST", "/v1/trading/accounts/"+id+"/enable", map[string]any{"enabled": true}, nil); r.status != 401 {
		t.Fatalf("expected 401 without session, got %d", r.status)
	}
}

func TestInternalAccountCredentialsRequireToken(t *testing.T) {
	h := newHarness(t)
	a, err := h.feat.ExnessAcct.Create(h.own(), exnessInput("Utama"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := h.feat.ExnessAcct.SetActive(h.own(), a.ID); err != nil {
		t.Fatal(err)
	}
	px := h.wired.TradingEgressProxy
	h.engineToken("tok-123")

	call := func(path, tok string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodGet, path, nil)
		if tok != "" {
			req.Header.Set("Proxy-Authorization", "Bearer "+tok)
		}
		rr := httptest.NewRecorder()
		px.ServeHTTP(rr, req)
		return rr
	}
	if rr := call("/internal/trading/accounts/active/credentials", ""); rr.Code != http.StatusUnauthorized {
		t.Fatalf("no token: %d", rr.Code)
	}
	if rr := call("/internal/trading/accounts/active/credentials", "wrong"); rr.Code != http.StatusUnauthorized {
		t.Fatalf("wrong token: %d", rr.Code)
	}
	for _, p := range []string{"/internal/trading/accounts/active/credentials", "/internal/trading/accounts/" + a.ID + "/credentials"} {
		rr := call(p, "tok-123")
		if rr.Code != 200 {
			t.Fatalf("%s: %d %s", p, rr.Code, rr.Body)
		}
		var c map[string]string
		_ = json.Unmarshal(rr.Body.Bytes(), &c)
		if c["apiKey"] != "KEY-1" || c["apiSecret"] != "SEC-1" || c["accountId"] != "123456784821" || c["id"] != a.ID || c["mode"] != "real" || c["accountType"] != "auto" {
			t.Fatalf("creds: %+v", c)
		}
	}
	if rr := call("/internal/trading/accounts/nope/credentials", "tok-123"); rr.Code != 404 {
		t.Fatalf("unknown: %d", rr.Code)
	}
}

func exnessInput(alias string) exnessacct.Input {
	return exnessacct.Input{Alias: alias, AccountID: "123456784821", APIKey: "KEY-1", APISecret: "SEC-1"}
}

func TestTradingAccountEnableNotifiesEngine(t *testing.T) {
	h := newHarness(t)
	access := h.onboard()
	hdr := bearer(access)
	fe := &fakeEngine{}
	h.feat.Trading = newFakeEngine(t, fe)

	r := h.do("POST", "/v1/trading/accounts", map[string]any{"alias": "Utama", "accountId": "123456784821", "apiKey": "KEY-ENA-1", "apiSecret": "SEC-ENA-1", "mode": "demo"}, hdr)
	if r.status != http.StatusCreated {
		t.Fatalf("create %d %s", r.status, r.body)
	}
	id := r.json(t)["id"].(string)

	// Disabling an inactive account never calls the engine.
	if r := h.do("POST", "/v1/trading/accounts/"+id+"/enable", map[string]any{"enabled": false}, hdr); r.status != 200 {
		t.Fatalf("disable inactive %d", r.status)
	}
	if len(fe.calls) != 0 {
		t.Fatalf("engine called for inactive account: %v", fe.calls)
	}
	h.do("POST", "/v1/trading/accounts/"+id+"/enable", map[string]any{"enabled": true}, hdr)
	if r := h.do("POST", "/v1/trading/accounts/"+id+"/activate", nil, hdr); r.status != 200 {
		t.Fatalf("activate %d", r.status)
	}
	fe.calls = nil

	// Engine failure on disable: 502, registry rolls back to enabled + active.
	fe.failDeact = true
	r = h.do("POST", "/v1/trading/accounts/"+id+"/enable", map[string]any{"enabled": false}, hdr)
	if r.status != http.StatusBadGateway {
		t.Fatalf("expected 502 got %d %s", r.status, r.body)
	}
	if strings.Contains(string(r.body), "KEY-ENA-1") || strings.Contains(string(r.body), "SEC-ENA-1") {
		t.Fatalf("leak: %s", r.body)
	}
	cur, err := h.feat.ExnessAcct.Active(h.own())
	if err != nil || cur.ID != id || !cur.Enabled {
		t.Fatalf("not rolled back: %+v %v", cur, err)
	}

	// Success: engine gets exactly one deactivate call, registry has no active account.
	fe.failDeact = false
	fe.calls = nil
	r = h.do("POST", "/v1/trading/accounts/"+id+"/enable", map[string]any{"enabled": false}, hdr)
	if r.status != 200 || r.json(t)["isActive"] != false || r.json(t)["enabled"] != false {
		t.Fatalf("disable %d %s", r.status, r.body)
	}
	if len(fe.calls) != 1 || fe.calls[0] != "POST /v1/trading/accounts/deactivate" {
		t.Fatalf("call order: %v", fe.calls)
	}
	if strings.Contains(string(r.body), "SEC-ENA-1") || strings.Contains(string(r.body), "KEY-ENA-1") {
		t.Fatalf("leak: %s", r.body)
	}

	// Re-enabling does not activate and does not call the engine.
	fe.calls = nil
	if r := h.do("POST", "/v1/trading/accounts/"+id+"/enable", map[string]any{"enabled": true}, hdr); r.status != 200 || r.json(t)["isActive"] != false {
		t.Fatalf("enable %d %s", r.status, r.body)
	}
	if len(fe.calls) != 0 {
		t.Fatalf("engine called on enable: %v", fe.calls)
	}
}

func TestTradingAccountDeleteActiveDeactivatesEngine(t *testing.T) {
	h := newHarness(t)
	access := h.onboard()
	hdr := bearer(access)
	fe := &fakeEngine{}
	h.feat.Trading = newFakeEngine(t, fe)
	mk := func() string {
		r := h.do("POST", "/v1/trading/accounts", map[string]any{"alias": "Utama", "accountId": "123456784821", "apiKey": "KEY-DEL-1", "apiSecret": "SEC-DEL-1", "mode": "demo"}, hdr)
		if r.status != http.StatusCreated {
			t.Fatalf("create %d %s", r.status, r.body)
		}
		return r.json(t)["id"].(string)
	}
	id := mk()
	if r := h.do("POST", "/v1/trading/accounts/"+id+"/activate", nil, hdr); r.status != 200 {
		t.Fatalf("activate %d", r.status)
	}

	fe.failDeact = true
	fe.calls = nil
	r := h.do("DELETE", "/v1/trading/accounts/"+id, nil, hdr)
	if r.status != http.StatusBadGateway {
		t.Fatalf("expected 502 got %d %s", r.status, r.body)
	}
	if strings.Contains(string(r.body), "KEY-DEL-1") || strings.Contains(string(r.body), "SEC-DEL-1") {
		t.Fatalf("leak: %s", r.body)
	}
	if cur, err := h.feat.ExnessAcct.Active(h.own()); err != nil || cur.ID != id {
		t.Fatalf("registry must be unchanged: %+v %v", cur, err)
	}

	fe.failDeact = false
	fe.calls = nil
	if r := h.do("DELETE", "/v1/trading/accounts/"+id, nil, hdr); r.status != http.StatusNoContent {
		t.Fatalf("delete %d %s", r.status, r.body)
	}
	if len(fe.calls) != 1 || fe.calls[0] != "POST /v1/trading/accounts/deactivate" {
		t.Fatalf("calls: %v", fe.calls)
	}
	if _, err := h.feat.ExnessAcct.Get(h.own(), id); !errors.Is(err, exnessacct.ErrNotFound) {
		t.Fatalf("not deleted: %v", err)
	}

	// Inactive account: no engine call.
	id2 := mk()
	fe.calls = nil
	if r := h.do("DELETE", "/v1/trading/accounts/"+id2, nil, hdr); r.status != http.StatusNoContent || len(fe.calls) != 0 {
		t.Fatalf("inactive delete %d calls=%v", r.status, fe.calls)
	}
}

func TestTradingAccountRestoreFailureIsAudited(t *testing.T) {
	h := newHarness(t)
	access := h.onboard()
	hdr := bearer(access)
	fe := &fakeEngine{failDeact: true}
	h.feat.Trading = newFakeEngine(t, fe)
	r := h.do("POST", "/v1/trading/accounts", map[string]any{"alias": "Utama", "accountId": "123456784821", "apiKey": "KEY-RS-1", "apiSecret": "SEC-RS-1", "mode": "demo"}, hdr)
	id := r.json(t)["id"].(string)
	h.do("POST", "/v1/trading/accounts/"+id+"/activate", nil, hdr)

	// Make the restore fail: remove the row while the engine call is failing.
	fe.onDeact = func() {
		_, _ = h.feat.ExnessAcct.DB.ExecContext(context.Background(), `DELETE FROM exness_accounts WHERE id=$1`, id)
	}
	r = h.do("POST", "/v1/trading/accounts/"+id+"/enable", map[string]any{"enabled": false}, hdr)
	if r.status != http.StatusBadGateway || strings.Contains(string(r.body), "KEY-RS-1") || strings.Contains(string(r.body), "SEC-RS-1") {
		t.Fatalf("got %d %s", r.status, r.body)
	}
	rows, _ := h.st.ListAudit(t.Context(), db.ListAuditParams{PageLimit: 50})
	found := false
	for _, a := range rows {
		if a.Action == "trading.account.enable.rollback" && a.Outcome == "failure" {
			found = true
		}
	}
	if !found {
		t.Fatal("restore failure must be audited")
	}
}

func TestTradingAccountUpdateActiveReactivatesEngine(t *testing.T) {
	h := newHarness(t)
	access := h.onboard()
	hdr := bearer(access)
	fe := &fakeEngine{}
	h.feat.Trading = newFakeEngine(t, fe)
	r := h.do("POST", "/v1/trading/accounts", map[string]any{"alias": "Utama", "accountId": "123456784821", "apiKey": "KEY-UP-1", "apiSecret": "SEC-UP-1", "mode": "demo"}, hdr)
	id := r.json(t)["id"].(string)
	h.do("POST", "/v1/trading/accounts/"+id+"/activate", nil, hdr)

	// Alias only: no engine call.
	fe.calls, fe.active = nil, nil
	if r := h.do("PUT", "/v1/trading/accounts/"+id, map[string]any{"alias": "Baru"}, hdr); r.status != 200 || len(fe.calls) != 0 {
		t.Fatalf("alias update %d %s calls=%v", r.status, r.body, fe.calls)
	}
	// Credential change: re-activation.
	r = h.do("PUT", "/v1/trading/accounts/"+id, map[string]any{"alias": "Baru", "apiKey": "KEY-UP-2", "apiSecret": "SEC-UP-2"}, hdr)
	if r.status != 200 || len(fe.calls) != 1 || fe.calls[0] != "POST /v1/trading/accounts/active" || len(fe.active) != 1 || fe.active[0] != id {
		t.Fatalf("update %d %s calls=%v active=%v", r.status, r.body, fe.calls, fe.active)
	}
	// Engine failure: 502 without secrets.
	fe.failAct = true
	r = h.do("PUT", "/v1/trading/accounts/"+id, map[string]any{"alias": "Baru", "apiKey": "KEY-UP-3"}, hdr)
	if r.status != http.StatusBadGateway || strings.Contains(string(r.body), "KEY-UP-3") {
		t.Fatalf("expected 502 got %d %s", r.status, r.body)
	}
}
