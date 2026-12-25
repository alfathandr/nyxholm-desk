package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/exnessacct"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

const (
	secKey    = "SECKEY-9f3a7c1d2b"
	secSecret = "SECSECRET-4e8b6a0c5d"
	secAcctID = "778899001122"
)

// lockedBuffer is a goroutine safe log sink.
type lockedBuffer struct {
	mu sync.Mutex
	b  bytes.Buffer
}

func (l *lockedBuffer) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.b.Write(p)
}

func (l *lockedBuffer) String() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.b.String()
}

// leakEngine is a hostile fake engine: it echoes the credentials it receives in free text, in specs and in error
// details, which is the worst case for the gateway's response and storage paths.
func leakEngine(t *testing.T, mode *string) *tradingx.Service {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req map[string]string
		_ = json.NewDecoder(r.Body).Decode(&req)
		switch r.URL.Path {
		case "/v1/trading/accounts/test-connection":
			echo := fmt.Sprintf("login ok key=%s secret=%s", req["apiKey"], req["apiSecret"])
			if *mode == "error" {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusUnauthorized)
				_ = json.NewEncoder(w).Encode(map[string]string{"code": "auth_failed", "title": "bad " + req["apiKey"], "detail": echo})
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "message": echo, "currency": "usd", "leverage": 500,
				"balance": "10.0", "equity": "10.0", "symbols": []string{"XAUUSDc"},
				"specs": []map[string]any{{"symbol": "XAUUSDc", "note": echo, "apiSecret": req["apiSecret"]}}})
		case "/v1/trading/accounts/active":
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

func assertClean(t *testing.T, where, body string, bad ...string) {
	t.Helper()
	for _, b := range bad {
		if strings.Contains(body, b) {
			t.Errorf("%s leaks %q:\n%s", where, b, body)
		}
	}
}

// TestSecurityExnessResponsesLogsAndAuditNeverLeakSecrets drives every account endpoint with a hostile engine and
// checks responses, logs and the audit table for the raw API key, API secret and unmasked account id.
func TestSecurityExnessResponsesLogsAndAuditNeverLeakSecrets(t *testing.T) {
	sink := &lockedBuffer{}
	testLogSink = sink
	t.Cleanup(func() { testLogSink = nil })

	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)
	mode := "ok"
	h.feat.Trading = leakEngine(t, &mode)
	bad := []string{secKey, secSecret, secAcctID}

	create := h.do("POST", "/v1/trading/accounts", map[string]any{"alias": "Sec", "accountId": secAcctID, "apiKey": secKey, "apiSecret": secSecret, "mode": "demo"}, hdr)
	if create.status != http.StatusCreated {
		t.Fatalf("create %d %s", create.status, create.body)
	}
	assertClean(t, "create", string(create.body), bad...)
	id := create.json(t)["id"].(string)
	if !strings.Contains(string(create.body), "••••1122") {
		t.Fatalf("create must carry the masked id: %s", create.body)
	}

	steps := []struct {
		name, method, path string
		body               any
		want               int
	}{
		{"list", "GET", "/v1/trading/accounts", nil, 200},
		{"update", "PUT", "/v1/trading/accounts/" + id, map[string]any{"alias": "Sec2", "accountId": secAcctID, "mode": "demo"}, 200},
		{"test", "POST", "/v1/trading/accounts/" + id + "/test", nil, 200},
		{"activate", "POST", "/v1/trading/accounts/" + id + "/activate", nil, 200},
		{"enable", "POST", "/v1/trading/accounts/" + id + "/enable", map[string]any{"enabled": true}, 200},
		{"list again", "GET", "/v1/trading/accounts", nil, 200},
	}
	for _, s := range steps {
		r := h.do(s.method, s.path, s.body, hdr)
		if r.status != s.want {
			t.Fatalf("%s: %d %s", s.name, r.status, r.body)
		}
		assertClean(t, s.name+" response", string(r.body), bad...)
	}

	// Engine error path: the 502 problem body must not echo the credentials either.
	mode = "error"
	r := h.do("POST", "/v1/trading/accounts/"+id+"/test", nil, hdr)
	if r.status != http.StatusBadGateway {
		t.Fatalf("error path: %d %s", r.status, r.body)
	}
	assertClean(t, "test error response", string(r.body), bad...)

	// Unknown id and validation errors must not reflect submitted secrets.
	r = h.do("POST", "/v1/trading/accounts", map[string]any{"alias": "", "accountId": secAcctID, "apiKey": secKey, "apiSecret": secSecret}, hdr)
	assertClean(t, "validation error", string(r.body), bad...)

	// Service level view (Get) as JSON.
	acc, err := h.feat.ExnessAcct.Get(t.Context(), id)
	if err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(acc)
	assertClean(t, "Account JSON", string(raw), bad...)

	// Stored last test message (shown in the list) must be clean as well.
	assertClean(t, "stored lastTestMessage", acc.LastTestMessage, bad...)

	// Audit table: every column of every row.
	rows, err := h.st.DB.Query(`SELECT action || ' ' || outcome || ' ' || actor || ' ' || ip || ' ' || detail FROM audit`)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	n := 0
	for rows.Next() {
		var line string
		_ = rows.Scan(&line)
		assertClean(t, "audit row", line, bad...)
		n++
	}
	if n == 0 {
		t.Fatal("expected audit rows")
	}

	// Logs (JSON handler at debug level, stricter than the production logx handler).
	assertClean(t, "log output", sink.String(), bad...)
}

// TestSecurityEngineCredentialEndpointIsTheOnlyPlaceSecretsAppear documents the single intended exposure: the
// token protected internal endpoint. It must refuse requests without the proxy token and must not log the secrets.
func TestSecurityInternalCredentialsEndpointNotLogged(t *testing.T) {
	sink := &lockedBuffer{}
	testLogSink = sink
	t.Cleanup(func() { testLogSink = nil })

	h := newHarness(t, true)
	a, err := h.feat.ExnessAcct.Create(t.Context(), exnessacct.Input{Alias: "X", AccountID: secAcctID, APIKey: secKey, APISecret: secSecret})
	if err != nil {
		t.Fatal(err)
	}
	px := h.wired.TradingEgressProxy
	px.SetProxyToken("tok-sec")
	for _, tok := range []string{"", "bad"} {
		req := httptest.NewRequest(http.MethodGet, "/internal/trading/accounts/"+a.ID+"/credentials", nil)
		if tok != "" {
			req.Header.Set("Proxy-Authorization", "Bearer "+tok)
		}
		rr := httptest.NewRecorder()
		px.ServeHTTP(rr, req)
		if rr.Code != http.StatusUnauthorized {
			t.Fatalf("token %q: %d", tok, rr.Code)
		}
		assertClean(t, "unauthorized body", rr.Body.String(), secKey, secSecret)
	}
	req := httptest.NewRequest(http.MethodGet, "/internal/trading/accounts/"+a.ID+"/credentials", nil)
	req.Header.Set("Proxy-Authorization", "Bearer tok-sec")
	px.ServeHTTP(httptest.NewRecorder(), req)
	assertClean(t, "log output", sink.String(), secKey, secSecret, "tok-sec")
	rows, _ := h.st.DB.Query(`SELECT detail FROM audit`)
	defer rows.Close()
	for rows.Next() {
		var d string
		_ = rows.Scan(&d)
		assertClean(t, "audit", d, secKey, secSecret, "tok-sec")
	}
}

// TestSecurityDeskEventsNeverExposeSecrets sends engine events that (wrongly) carry credentials and checks the
// stored payload, the events API (list and by id) and the rendered message.
func TestSecurityDeskEventsNeverExposeSecrets(t *testing.T) {
	h, hdr, p := deskSetup(t)
	var sent []string
	var mu sync.Mutex
	p.send = func(_ context.Context, _ string, _ []string, text string) tradingNotificationTestResponse {
		mu.Lock()
		sent = append(sent, text)
		mu.Unlock()
		return tradingNotificationTestResponse{SentCount: 1, Results: []tradingNotificationDeliveryResult{{OK: true}}}
	}
	payload := fmt.Sprintf(`{"event":"position_closed","mode":"real","instrument":"XAUUSD","side":"sell","volume":"0.05","netPnl":"5.00","currency":"USD",`+
		`"apiKey":%q,"apiSecret":%q,"password":"PW-SECRET-77","token":"TOK-SECRET-88","nested":{"api_key":%q,"authorization":"Bearer ey.AUTH-SECRET-99"}}`,
		secKey, secSecret, secKey)
	code, _, id := fireDesk(h, payload)
	if code != http.StatusOK && code != http.StatusAccepted {
		t.Fatalf("code=%d", code)
	}
	waitDelivery(t, h, id, tradingx.DeliverySent)
	bad := []string{secKey, secSecret, "PW-SECRET-77", "TOK-SECRET-88", "AUTH-SECRET-99"}

	if r := h.do("GET", "/v1/trading/events/"+id, nil, hdr); r.status != 200 {
		t.Fatalf("get event %d", r.status)
	} else {
		assertClean(t, "event by id", string(r.body), bad...)
	}
	r := h.do("GET", "/v1/trading/events", nil, hdr)
	if r.status != 200 {
		t.Fatalf("list events %d", r.status)
	}
	assertClean(t, "event list", string(r.body), bad...)
	mu.Lock()
	defer mu.Unlock()
	for _, s := range sent {
		assertClean(t, "WA message", s, bad...)
	}
}
