package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"

	"golang.org/x/oauth2"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/authtest"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/config"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/googlefake"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpapi"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/objstore"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

const (
	rpID  = "app.alfathandr.tech"
	appOr = "https://app.alfathandr.tech"
	email = "alfathandr@gmail.com"
)

type harness struct {
	t      *testing.T
	srv    *httptest.Server
	st     *store.Store
	svc    *auth.Service
	feat   *Features
	fake   *googlefake.Server
	r2     *objstore.Memory
	hibp   *httptest.Server
	wired  *Wired
	cookie map[string]string // minimal cookie jar (Secure cookies are never sent over http by net/http)
}

// testLogSink, when set by a test (non parallel), receives every log line the gateway under test writes.
var testLogSink io.Writer

// offline refuses every request, so results never depend on the live exchange rate.
type offline struct{}

func (offline) RoundTrip(*http.Request) (*http.Response, error) {
	return nil, errors.New("offline in tests")
}

func newHarness(t *testing.T, accessDisabled bool) *harness {
	t.Helper()
	return newHarnessWith(t, accessDisabled, nil, 9)
}

// newHarnessWithFake builds a fresh gateway (own DB, KEK) against an existing fake Google (a fresh VPS).
func newHarnessWithFake(t *testing.T, fake *googlefake.Server, kek byte) *harness {
	t.Helper()
	return newHarnessWith(t, true, fake, kek)
}

func newHarnessWith(t *testing.T, accessDisabled bool, fake *googlefake.Server, kek byte) *harness {
	t.Helper()
	ctx := context.Background()
	st, err := store.Open(ctx, t.TempDir()+"/g.db")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	origin, _ := url.Parse(appOr)
	cfg := &config.Config{
		Env: config.EnvDev, AppOrigin: origin, RPID: rpID, AllowedEmail: email, AccessDisabled: accessDisabled,
		AccessTeamDomain: "team.cloudflareaccess.com", AccessAUD: "aud", KEK: bytes.Repeat([]byte{kek}, 32),
		GoogleClientID: "client-id", GoogleSecret: "client-secret", GoogleClientIDA: "client-id-a", GoogleSecretA: "client-secret-a", Version: "0.1.0-test", Build: "abc1234",
	}
	log := slog.New(slog.DiscardHandler)
	if testLogSink != nil {
		log = slog.New(slog.NewJSONHandler(testLogSink, &slog.HandlerOptions{Level: slog.LevelDebug}))
	}
	if fake == nil {
		fake = googlefake.New(t)
	}
	hibpSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte("1E4C9B93F3F0682250B6CF8331B7EE68FD8:3\r\n"))
	}))
	t.Cleanup(hibpSrv.Close)
	r2 := objstore.NewMemory()
	wired, err := Build(ctx, cfg, st, log, Options{
		HTTPClient:     egress.NewPolicy().AllowPrivateForTests().Client(5 * time.Second),
		DriveEndpoint:  fake.URL,
		GoogleEndpoint: &oauth2.Endpoint{AuthURL: fake.AuthEndpoint(), TokenURL: fake.TokenEndpoint()},
		RevokeURL:      fake.RevokeEndpoint(),
		Verifier:       googlefake.Verifier{Verified: true},
		R2:             r2,
		HIBPBase:       hibpSrv.URL,
		SSHPolicy:      sshx.DialPolicy{AllowLoopback: true},
		PublicHTTP:     egress.NewPolicy("*").AllowPrivateForTests().Client(5 * time.Second),
		FXHTTP:         &http.Client{Transport: offline{}},
	})
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(httpapi.NewRouter(httpapi.Deps{Config: cfg, Log: log, V1: wired.V1, WS: wired.WS, TradingWS: wired.TradingWS, TradingChat: wired.TradingChat, Fwd: wired.Fwd, Hooks: wired.Hooks, AI: wired.AI, CF: wired.CF, GAPI: wired.GAPI, Mail: wired.Mail, WA: wired.WA, Hermes: wired.Hermes, Events: wired.Events, GH: wired.GH, SSHStream: wired.SSHStream, MonFollow: wired.MonFollow, Extra: wired.Extra}))
	t.Cleanup(srv.Close)
	return &harness{t: t, srv: srv, st: st, svc: wired.Auth, feat: wired.Features, fake: fake, r2: r2, hibp: hibpSrv, wired: wired, cookie: map[string]string{}}
}

type resp struct {
	status int
	body   []byte
	header http.Header
}

func (r resp) json(t *testing.T) map[string]any {
	t.Helper()
	var m map[string]any
	if err := json.Unmarshal(r.body, &m); err != nil {
		t.Fatalf("not json (%d): %s", r.status, r.body)
	}
	return m
}

func (h *harness) do(method, path string, body any, hdr map[string]string) resp {
	h.t.Helper()
	var rd io.Reader
	if body != nil {
		switch b := body.(type) {
		case []byte:
			rd = bytes.NewReader(b)
		default:
			raw, _ := json.Marshal(b)
			rd = bytes.NewReader(raw)
		}
	}
	req, _ := http.NewRequest(method, h.srv.URL+path, rd)
	req.Header.Set("Origin", appOr)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	for k, v := range hdr {
		req.Header.Set(k, v)
	}
	for n, v := range h.cookie {
		req.AddCookie(&http.Cookie{Name: n, Value: v})
	}
	res, err := http.DefaultClient.Do(req)
	if err != nil {
		h.t.Fatal(err)
	}
	defer func() { _ = res.Body.Close() }()
	for _, c := range res.Cookies() {
		if c.MaxAge < 0 || c.Value == "" {
			delete(h.cookie, c.Name)
		} else {
			h.cookie[c.Name] = c.Value
		}
	}
	raw, _ := io.ReadAll(res.Body)
	return resp{status: res.StatusCode, body: raw, header: res.Header}
}

func bearer(tok string) map[string]string { return map[string]string{"Authorization": "Bearer " + tok} }

// onboard registers the first passkey and returns the authenticator and access token.
func (h *harness) onboard() (*authtest.Authenticator, string) {
	h.t.Helper()
	va := authtest.New(h.t, rpID, appOr)
	b := h.do("POST", "/v1/auth/passkey/register/begin", map[string]string{"deviceLabel": "MacBook · Chrome"}, nil)
	if b.status != 200 {
		h.t.Fatalf("begin registration: %d %s", b.status, b.body)
	}
	opts := b.json(h.t)
	f := h.do("POST", "/v1/auth/passkey/register/finish", map[string]any{"credential": json.RawMessage(va.Register(opts))}, nil)
	if f.status != 200 {
		h.t.Fatalf("finish registration: %d %s", f.status, f.body)
	}
	return va, f.json(h.t)["accessToken"].(string)
}

func (h *harness) stepUp(va *authtest.Authenticator, access string) string {
	h.t.Helper()
	b := h.do("POST", "/v1/auth/stepup/begin", nil, bearer(access))
	if b.status != 200 {
		h.t.Fatalf("stepup begin: %d %s", b.status, b.body)
	}
	f := h.do("POST", "/v1/auth/stepup/finish", map[string]any{"credential": json.RawMessage(va.Assert(b.json(h.t)))}, bearer(access))
	if f.status != 200 {
		h.t.Fatalf("stepup finish: %d %s", f.status, f.body)
	}
	return f.json(h.t)["token"].(string)
}

func (h *harness) login(va *authtest.Authenticator) resp {
	h.t.Helper()
	b := h.do("POST", "/v1/auth/passkey/login/begin", nil, nil)
	if b.status != 200 {
		h.t.Fatalf("login begin: %d %s", b.status, b.body)
	}
	return h.do("POST", "/v1/auth/passkey/login/finish", map[string]any{"credential": json.RawMessage(va.Assert(b.json(h.t)))}, nil)
}

func TestOnboardingThenSessionLifecycle(t *testing.T) {
	h := newHarness(t, true)

	st := h.do("GET", "/v1/auth/status", nil, nil).json(t)
	if st["hasPasskey"] != false || st["authenticated"] != false || st["accessEmail"] != email {
		t.Fatalf("fresh status: %v", st)
	}
	if r := h.do("POST", "/v1/auth/passkey/login/begin", nil, nil); r.status != 409 || r.json(t)["code"] != "no_passkey" {
		t.Fatalf("login before onboarding: %d %s", r.status, r.body)
	}

	va, access := h.onboard()
	if h.cookie["nx_rt"] == "" {
		t.Fatal("refresh cookie must be set at first registration")
	}
	if st := h.do("GET", "/v1/auth/status", nil, bearer(access)).json(t); st["hasPasskey"] != true || st["authenticated"] != true {
		t.Fatalf("status after onboarding: %v", st)
	}

	sessions := h.do("GET", "/v1/auth/sessions", nil, bearer(access)).json(t)["items"].([]any)
	if len(sessions) != 1 || sessions[0].(map[string]any)["current"] != true || sessions[0].(map[string]any)["deviceLabel"] != "MacBook · Chrome" {
		t.Fatalf("sessions: %v", sessions)
	}

	// Refresh rotates the cookie; an immediate replay of the previous cookie is a race, not theft.
	old := h.cookie["nx_rt"]
	r := h.do("POST", "/v1/auth/refresh", nil, nil)
	if r.status != 200 || h.cookie["nx_rt"] == old {
		t.Fatalf("refresh: %d %s", r.status, r.body)
	}
	access = r.json(t)["accessToken"].(string)
	newCookie := h.cookie["nx_rt"]
	h.cookie["nx_rt"] = old
	if r := h.do("POST", "/v1/auth/refresh", nil, nil); r.status != 409 || r.json(t)["code"] != "refresh_race" {
		t.Fatalf("replay within grace: %d %s", r.status, r.body)
	}
	h.cookie["nx_rt"] = newCookie

	// Logout revokes the session; the access token stops working immediately.
	if r := h.do("POST", "/v1/auth/logout", nil, bearer(access)); r.status != 204 {
		t.Fatalf("logout: %d %s", r.status, r.body)
	}
	if r := h.do("GET", "/v1/auth/sessions", nil, bearer(access)); r.status != 401 {
		t.Fatalf("revoked token: %d", r.status)
	}

	// Log back in with the passkey.
	if r := h.login(va); r.status != 200 {
		t.Fatalf("login: %d %s", r.status, r.body)
	}
}

func TestProtectedOperationsRequireSession(t *testing.T) {
	h := newHarness(t, true)
	for _, c := range []struct{ m, p string }{
		{"GET", "/v1/auth/sessions"}, {"GET", "/v1/auth/passkeys"}, {"POST", "/v1/auth/logout"}, {"POST", "/v1/auth/stepup/begin"},
		{"GET", "/v1/vault/bundle"}, {"GET", "/v1/audit"}, {"GET", "/v1/system/status"}, {"GET", "/v1/integrations"},
	} {
		if r := h.do(c.m, c.p, nil, nil); r.status != 401 || r.json(t)["code"] != "unauthenticated" {
			t.Errorf("%s %s without session: %d %s", c.m, c.p, r.status, r.body)
		}
		if r := h.do(c.m, c.p, nil, bearer("garbage")); r.status != 401 {
			t.Errorf("%s %s with garbage token: %d", c.m, c.p, r.status)
		}
	}
}

func TestStepUpGatesDestructiveOperations(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	pk := h.do("GET", "/v1/auth/passkeys", nil, bearer(access)).json(t)["items"].([]any)[0].(map[string]any)
	id := pk["id"].(string)
	if pk["prf"] != true {
		t.Fatal("prf support must be reported")
	}

	if r := h.do("DELETE", "/v1/auth/passkeys/"+id, nil, bearer(access)); r.status != 400 {
		// X-StepUp is a required header in the contract, so a missing header fails validation.
		t.Fatalf("missing step-up header: %d %s", r.status, r.body)
	}
	if r := h.do("DELETE", "/v1/auth/passkeys/"+id, nil, map[string]string{"Authorization": "Bearer " + access, "X-StepUp": "forged"}); r.status != 403 || r.json(t)["code"] != "step_up_required" {
		t.Fatalf("forged step-up: %d %s", r.status, r.body)
	}
	step := h.stepUp(va, access)
	hdr := map[string]string{"Authorization": "Bearer " + access, "X-StepUp": step}
	if r := h.do("DELETE", "/v1/auth/passkeys/"+id, nil, hdr); r.status != 409 || r.json(t)["code"] != "last_passkey" {
		t.Fatalf("last passkey: %d %s", r.status, r.body)
	}
	// A step-up token is bound to its session: another session cannot reuse it.
	va2 := authtest.New(t, rpID, appOr)
	_ = va2
	other := newHarness(t, true)
	_, access2 := other.onboard()
	if r := other.do("DELETE", "/v1/auth/passkeys/"+id, nil, map[string]string{"Authorization": "Bearer " + access2, "X-StepUp": step}); r.status != 403 {
		t.Fatalf("step-up from another session must fail: %d", r.status)
	}
}

func TestBrowserSessionStepUpOnlyAuthorizesOperationalChanges(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	const beginPath = "/v1/auth/stepup/begin?allowTrusted=true"
	other := h.sibling()
	if r := other.do("POST", beginPath, nil, bearer(access)); r.status != 401 || r.header.Get("Set-Cookie") != "" {
		t.Fatalf("an access token alone must not issue a grant or start a passkey challenge: %d %s", r.status, r.body)
	}
	b := other.do("POST", "/v1/auth/passkey/login/begin", nil, nil)
	login := other.do("POST", "/v1/auth/passkey/login/finish", map[string]any{
		"credential": json.RawMessage(va.Assert(b.json(t))), "rememberDevice": true,
	}, nil)
	if login.status != 200 {
		t.Fatalf("remembered login: %d %s", login.status, login.body)
	}
	if r := other.do("POST", beginPath, nil, bearer(access)); r.status != 401 {
		t.Fatalf("a refresh cookie from another session must be rejected: %d %s", r.status, r.body)
	}
	if r := other.do("POST", beginPath, nil, bearer(login.json(t)["accessToken"].(string))); r.status != 201 {
		t.Fatalf("remembered browser should also receive an operational token: %d %s", r.status, r.body)
	}
	grant := h.do("POST", beginPath, nil, bearer(access))
	if grant.status != 201 || grant.header.Get("Set-Cookie") != "" {
		t.Fatalf("ordinary browser session needs a grant without a passkey challenge: %d %s", grant.status, grant.body)
	}
	hdr := bearer(access)
	hdr["X-StepUp"] = grant.json(t)["token"].(string)
	if r := h.do("POST", "/v1/runbook/runs", map[string]any{"name": "Routine operation", "steps": 1}, hdr); r.status != 200 {
		t.Fatalf("operational token was rejected: %d %s", r.status, r.body)
	}
	if r := h.do("POST", "/v1/auth/passkey/register/begin", map[string]string{"deviceLabel": "Unapproved"}, hdr); r.status != 403 {
		t.Fatalf("operational token must not authorize passkey management: %d %s", r.status, r.body)
	}
	hdr["Authorization"] = "Bearer " + login.json(t)["accessToken"].(string)
	if r := h.do("POST", "/v1/runbook/runs", map[string]any{"name": "Other session", "steps": 1}, hdr); r.status != 403 {
		t.Fatalf("operational token must be session-bound: %d %s", r.status, r.body)
	}
}

func TestAdditionalPasskeyNeedsSessionAndStepUp(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()

	second := authtest.New(t, rpID, appOr)
	// Signed out: refused.
	anon := h.sibling()
	if r := anon.do("POST", "/v1/auth/passkey/register/begin", map[string]string{"deviceLabel": "x"}, nil); r.status != 401 {
		t.Fatalf("anonymous second registration: %d %s", r.status, r.body)
	}
	// Signed in without step-up: refused.
	if r := h.do("POST", "/v1/auth/passkey/register/begin", map[string]string{"deviceLabel": "iPhone"}, bearer(access)); r.status != 403 {
		t.Fatalf("no step-up: %d %s", r.status, r.body)
	}
	hdr := map[string]string{"Authorization": "Bearer " + access, "X-StepUp": h.stepUp(va, access)}
	b := h.do("POST", "/v1/auth/passkey/register/begin", map[string]string{"deviceLabel": "iPhone"}, hdr)
	if b.status != 200 {
		t.Fatalf("with step-up: %d %s", b.status, b.body)
	}
	f := h.do("POST", "/v1/auth/passkey/register/finish", map[string]any{"credential": json.RawMessage(second.Register(b.json(t))), "deviceLabel": "iPhone"}, hdr)
	if f.status != 200 {
		t.Fatalf("finish second: %d %s", f.status, f.body)
	}
	if items := h.do("GET", "/v1/auth/passkeys", nil, bearer(access)).json(t)["items"].([]any); len(items) != 2 {
		t.Fatalf("expected 2 passkeys, got %d", len(items))
	}
	// Now deletion of one is allowed (with step-up).
	step := h.stepUp(va, access)
	id := h.do("GET", "/v1/auth/passkeys", nil, bearer(access)).json(t)["items"].([]any)[1].(map[string]any)["id"].(string)
	if r := h.do("DELETE", "/v1/auth/passkeys/"+id, nil, map[string]string{"Authorization": "Bearer " + access, "X-StepUp": step}); r.status != 204 {
		t.Fatalf("delete: %d %s", r.status, r.body)
	}
}

func TestLoginLockoutAfterRepeatedFailures(t *testing.T) {
	h := newHarness(t, true)
	h.onboard()
	attacker := authtest.New(t, rpID, appOr) // unknown credential
	attacker.Handle = []byte("x")
	h.cookie = map[string]string{}
	var last resp
	for i := 0; i < 5; i++ {
		b := h.do("POST", "/v1/auth/passkey/login/begin", nil, nil)
		if b.status != 200 {
			t.Fatalf("begin %d: %d %s", i, b.status, b.body)
		}
		last = h.do("POST", "/v1/auth/passkey/login/finish", map[string]any{"credential": json.RawMessage(attacker.Assert(b.json(t)))}, nil)
		if last.status != 401 {
			t.Fatalf("bad assertion %d must be 401, got %d %s", i, last.status, last.body)
		}
	}
	r := h.do("POST", "/v1/auth/passkey/login/begin", nil, nil)
	if r.status != 429 || r.header.Get("Retry-After") == "" || r.json(t)["code"] != "temporarily_locked" {
		t.Fatalf("6th attempt must be locked: %d %s", r.status, r.body)
	}
	rows, _ := h.st.ListAudit(context.Background(), db.ListAuditParams{PageLimit: 50})
	var failures, lockouts int
	for _, a := range rows {
		switch a.Action {
		case audit.ActionLogin:
			if a.Outcome == audit.Failure {
				failures++
			}
		case audit.ActionLockout:
			lockouts++
		}
	}
	if failures != 5 || lockouts == 0 {
		t.Fatalf("audit: %d login failures, %d lockouts", failures, lockouts)
	}
}

func TestRequestValidationAndRouting(t *testing.T) {
	h := newHarness(t, true)
	// Missing required field: rejected by the OpenAPI validator without leaking the reason.
	r := h.do("POST", "/v1/auth/passkey/register/begin", map[string]string{}, nil)
	if r.status != 400 || r.json(t)["code"] != "bad_request" || strings.Contains(string(r.body), "deviceLabel") {
		t.Fatalf("validation: %d %s", r.status, r.body)
	}
	if r := h.do("POST", "/v1/auth/passkey/register/begin", []byte("{not json"), nil); r.status != 400 {
		t.Fatalf("bad json: %d", r.status)
	}
	if r := h.do("GET", "/v1/nope", nil, nil); r.status != 404 || r.json(t)["code"] != "not_found" {
		t.Fatalf("unknown v1 path: %d %s", r.status, r.body)
	}
	if r := h.do("PATCH", "/v1/auth/status", nil, nil); r.status != 404 && r.status != 405 {
		t.Fatalf("wrong method must be denied: %d %s", r.status, r.body)
	}
	// Cross-origin writes never reach the handlers.
	if r := h.do("POST", "/v1/auth/logout", nil, map[string]string{"Origin": "https://evil.example"}); r.status != 403 || r.json(t)["code"] != "cross_origin_denied" {
		t.Fatalf("cross-origin: %d %s", r.status, r.body)
	}
	// Security headers are present on API responses.
	if r := h.do("GET", "/v1/auth/status", nil, nil); r.header.Get("Cache-Control") != "no-store" || r.header.Get("X-Content-Type-Options") != "nosniff" {
		t.Fatalf("headers: %v", r.header)
	}
}

func TestCookiesAreHardened(t *testing.T) {
	h := newHarness(t, true)
	req, _ := http.NewRequest("POST", h.srv.URL+"/v1/auth/passkey/register/begin", strings.NewReader(`{"deviceLabel":"x"}`))
	req.Header.Set("Origin", appOr)
	req.Header.Set("Content-Type", "application/json")
	res, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = res.Body.Close() }()
	var c *http.Cookie
	for _, x := range res.Cookies() {
		if x.Name == "nx_wa" {
			c = x
		}
	}
	if c == nil || !c.HttpOnly || !c.Secure || c.SameSite != http.SameSiteStrictMode || c.Path != "/v1/auth" {
		t.Fatalf("ceremony cookie must be HttpOnly+Secure+Strict on /v1/auth: %+v", c)
	}
}

func TestAccessGateRejectsMissingOrInvalidJWT(t *testing.T) {
	h := newHarness(t, false)
	for _, hdr := range []map[string]string{nil, {"Cf-Access-Jwt-Assertion": "not.a.jwt"}} {
		r := h.do("GET", "/v1/auth/status", nil, hdr)
		if r.status != 401 || r.json(t)["code"] != "unauthenticated" {
			t.Fatalf("access gate: %d %s", r.status, r.body)
		}
	}
}

func TestEveryOperationIsGatedOrExplicitlyPublic(t *testing.T) {
	swagger, err := apiSwagger()
	if err != nil {
		t.Fatal(err)
	}
	public := 0
	for path, item := range swagger.Paths.Map() {
		for method, op := range item.Operations() {
			if auth.IsPublic(op.OperationID) {
				public++
				continue
			}
			// every non-public operation must be rejected without a session
			h := globalHarness(t)
			p := strings.NewReplacer("{id}", "00000000-0000-0000-0000-000000000000", "{key}", "2026-11-16", "{prefix}", "ABCDE").Replace(path)
			r := h.do(method, "/v1"+p, nil, map[string]string{"X-StepUp": "x"})
			if r.status != 401 && r.status != 400 {
				t.Errorf("%s %s (%s) reachable without a session: %d", method, path, op.OperationID, r.status)
			}
		}
	}
	if public != len(publicOpsForTest) {
		t.Errorf("public operation set drifted: %d in spec-gate vs %d expected", public, len(publicOpsForTest))
	}
}

func TestMultiDeviceSessionsRevocation(t *testing.T) {
	h := newHarness(t, true)
	va, a1 := h.onboard()
	other := h.sibling()
	r := other.login(va)
	if r.status != 200 {
		t.Fatalf("second device login: %d %s", r.status, r.body)
	}
	a2 := r.json(t)["accessToken"].(string)

	items := h.do("GET", "/v1/auth/sessions", nil, bearer(a1)).json(t)["items"].([]any)
	if len(items) != 2 {
		t.Fatalf("2 sessions expected, got %d", len(items))
	}
	var otherID string
	for _, it := range items {
		m := it.(map[string]any)
		if m["current"] == false {
			otherID = m["id"].(string)
		}
	}
	if r := h.do("DELETE", "/v1/auth/sessions/00000000-0000-4000-8000-000000000000", nil, bearer(a1)); r.status != 404 {
		t.Fatalf("unknown session: %d", r.status)
	}
	if r := h.do("DELETE", "/v1/auth/sessions/"+otherID, nil, bearer(a1)); r.status != 204 {
		t.Fatalf("revoke other: %d %s", r.status, r.body)
	}
	if r := other.do("GET", "/v1/auth/sessions", nil, bearer(a2)); r.status != 401 {
		t.Fatalf("revoked device must be locked out immediately: %d", r.status)
	}

	third := h.sibling()
	a3 := third.login(va).json(t)["accessToken"].(string)
	if r := h.do("DELETE", "/v1/auth/sessions", nil, bearer(a1)); r.status != 204 {
		t.Fatalf("revoke all others: %d", r.status)
	}
	if r := third.do("GET", "/v1/auth/sessions", nil, bearer(a3)); r.status != 401 {
		t.Fatal("other sessions must be revoked")
	}
	if r := h.do("GET", "/v1/auth/sessions", nil, bearer(a1)); r.status != 200 {
		t.Fatal("current session must survive")
	}
}

func TestRefreshTokenTheftRevokesEverything(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	stolen := h.cookie["nx_rt"]
	// Legitimate client rotates the token.
	if r := h.do("POST", "/v1/auth/refresh", nil, nil); r.status != 200 {
		t.Fatalf("rotate: %d", r.status)
	}
	legit := h.cookie["nx_rt"]
	// Much later the attacker replays the stolen (already used) token.
	now := time.Now().Add(time.Minute)
	h.svc.Sessions.SetNowForTests(func() time.Time { return now })
	h.cookie["nx_rt"] = stolen
	r := h.do("POST", "/v1/auth/refresh", nil, nil)
	if r.status != 401 || r.json(t)["code"] != "session_revoked" {
		t.Fatalf("replay: %d %s", r.status, r.body)
	}
	if _, ok := h.cookie["nx_rt"]; ok {
		t.Fatal("refresh cookie must be cleared")
	}
	h.cookie["nx_rt"] = legit
	if r := h.do("POST", "/v1/auth/refresh", nil, nil); r.status != 401 {
		t.Fatalf("legitimate token of the revoked family must fail: %d", r.status)
	}
	if r := h.do("GET", "/v1/auth/sessions", nil, bearer(access)); r.status != 401 {
		t.Fatalf("access token must die with the family: %d", r.status)
	}
	rows, _ := h.st.ListAudit(context.Background(), db.ListAuditParams{PageLimit: 50})
	found := false
	for _, a := range rows {
		found = found || a.Action == audit.ActionReuseDetected
	}
	if !found {
		t.Fatal("reuse must be audited")
	}
	// No cookie / unknown cookie.
	h.cookie = map[string]string{}
	if r := h.do("POST", "/v1/auth/refresh", nil, nil); r.status != 401 {
		t.Fatalf("no cookie: %d", r.status)
	}
	h.cookie["nx_rt"] = "unknown"
	if r := h.do("POST", "/v1/auth/refresh", nil, nil); r.status != 401 {
		t.Fatalf("unknown cookie: %d", r.status)
	}
}

func TestStepUpFailureAndCeremonyErrors(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	// finish without begin (no ceremony cookie)
	h.cookie = map[string]string{}
	if r := h.do("POST", "/v1/auth/stepup/finish", map[string]any{"credential": map[string]any{"id": "x"}}, bearer(access)); r.status != 400 {
		t.Fatalf("no ceremony: %d %s", r.status, r.body)
	}
	b := h.do("POST", "/v1/auth/stepup/begin", nil, bearer(access))
	bad := authtest.New(t, rpID, appOr) // not registered
	bad.Handle = va.Handle
	if r := h.do("POST", "/v1/auth/stepup/finish", map[string]any{"credential": json.RawMessage(bad.Assert(b.json(t)))}, bearer(access)); r.status != 401 {
		t.Fatalf("unknown credential step-up: %d %s", r.status, r.body)
	}
	// login finish without ceremony
	h.cookie = map[string]string{}
	if r := h.do("POST", "/v1/auth/passkey/login/finish", map[string]any{"credential": map[string]any{"id": "x"}}, nil); r.status != 400 {
		t.Fatalf("login finish without ceremony: %d", r.status)
	}
	if r := h.do("POST", "/v1/auth/passkey/register/finish", map[string]any{"credential": map[string]any{"id": "x"}}, bearer(access)); r.status != 400 && r.status != 403 {
		t.Fatalf("register finish without ceremony: %d", r.status)
	}
}

func TestAuditTrailForOnboarding(t *testing.T) {
	h := newHarness(t, true)
	h.onboard()
	rows, _ := h.st.ListAudit(context.Background(), db.ListAuditParams{PageLimit: 50})
	if len(rows) == 0 || rows[0].Action != audit.ActionPasskeyRegistered || rows[0].Outcome != audit.Success || rows[0].Actor != email {
		t.Fatalf("audit trail: %+v", rows)
	}
}

// sibling returns a second "browser" (empty cookie jar) talking to the same gateway.
func (h *harness) sibling() *harness {
	c := *h
	c.cookie = map[string]string{}
	return &c
}
