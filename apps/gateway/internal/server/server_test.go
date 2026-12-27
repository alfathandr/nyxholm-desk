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

	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/config"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpapi"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/pgtest"
)

const (
	appOr    = "https://app.alfathandr.tech"
	email    = "pemilik@example.com"
	password = "kata sandi pemilik"
)

// cheapHash keeps tests fast. The default cost has its own test.
var cheapHash = auth.Cost{MemoryKiB: 64, Passes: 1}

type harness struct {
	t      *testing.T
	srv    *httptest.Server
	st     *store.Store
	svc    *auth.Service
	feat   *Features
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

func newHarness(t *testing.T) *harness {
	t.Helper()
	ctx := context.Background()
	st, err := store.Open(ctx, pgtest.URL(t))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	origin, _ := url.Parse(appOr)
	cfg := &config.Config{
		Env: config.EnvDev, AppOrigin: origin, KEK: bytes.Repeat([]byte{9}, 32),
		Version: "0.1.0-test", Build: "abc1234",
	}
	log := slog.New(slog.DiscardHandler)
	if testLogSink != nil {
		log = slog.New(slog.NewJSONHandler(testLogSink, &slog.HandlerOptions{Level: slog.LevelDebug}))
	}
	wired, err := Build(ctx, cfg, st, log, Options{
		PasswordCost: cheapHash,
		PublicHTTP:   egress.NewPolicy("*").AllowPrivateForTests().Client(5 * time.Second),
		FXHTTP:       &http.Client{Transport: offline{}},
	})
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(httpapi.NewRouter(httpapi.Deps{Config: cfg, Log: log, V1: wired.V1, TradingWS: wired.TradingWS, TradingChat: wired.TradingChat, WA: wired.WA, Hermes: wired.Hermes, Extra: wired.Extra}))
	t.Cleanup(srv.Close)
	return &harness{t: t, srv: srv, st: st, svc: wired.Auth, feat: wired.Features, wired: wired, cookie: map[string]string{}}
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

// onboard creates the admin and signs in on this browser.
func (h *harness) onboard() string {
	h.t.Helper()
	if _, err := h.svc.Users.EnsureAdmin(context.Background(), email, "Pemilik", password); err != nil {
		h.t.Fatal(err)
	}
	return h.mustLogin(email, password)
}

// admin creates the admin if there is none and returns the id.
func (h *harness) admin() string {
	h.t.Helper()
	if _, err := h.svc.Users.EnsureAdmin(context.Background(), email, "Pemilik", password); err != nil {
		h.t.Fatal(err)
	}
	u, err := h.st.GetUserByEmail(context.Background(), email)
	if err != nil {
		h.t.Fatal(err)
	}
	return u.ID
}

// own is a context that works on what the admin owns.
func (h *harness) own() context.Context {
	h.t.Helper()
	var id string
	_ = h.st.DB.QueryRow(`SELECT id FROM users WHERE email = $1`, email).Scan(&id)
	if id == "" {
		id = h.admin()
	}
	return owner.With(h.t.Context(), id)
}

// engineToken makes token the token of the admin's engine.
func (h *harness) engineToken(token string) {
	id := owner.From(h.own())
	h.wired.TradingEgressProxy.SetIdentify(func(got string) (string, bool) { return id, got == token })
}

// fromEngine sends a request the way the admin's engine does.
func (h *harness) fromEngine(w http.ResponseWriter, r *http.Request) {
	h.engineToken("engine")
	r.Header.Set("Authorization", "Bearer engine")
	h.wired.TradingEgressProxy.ServeHTTP(w, r)
}

// friend creates a user with the given bots and signs in on a browser of its own.
func (h *harness) friend(mail string, bots ...string) (*harness, string) {
	h.t.Helper()
	if _, err := h.svc.Users.Create(context.Background(), mail, "Teman", friendPassword, bots); err != nil {
		h.t.Fatal(err)
	}
	c := h.sibling()
	return c, c.mustLogin(mail, friendPassword)
}

const friendPassword = "kata sandi teman"

func (h *harness) login(mail, pass string) resp {
	h.t.Helper()
	return h.do("POST", "/v1/auth/login", map[string]any{"email": mail, "password": pass}, nil)
}

func (h *harness) mustLogin(mail, pass string) string {
	h.t.Helper()
	r := h.login(mail, pass)
	if r.status != 200 {
		h.t.Fatalf("login: %d %s", r.status, r.body)
	}
	return r.json(h.t)["accessToken"].(string)
}

func TestSessionLifecycle(t *testing.T) {
	h := newHarness(t)
	h.onboard()
	h.cookie = map[string]string{}
	r := h.login("  PEMILIK@example.com ", password)
	if r.status != 200 {
		t.Fatalf("login: %d %s", r.status, r.body)
	}
	me := r.json(t)["user"].(map[string]any)
	if me["email"] != email || me["role"] != "admin" || me["name"] != "Pemilik" || me["tradingReady"] != true || len(me["bots"].([]any)) != 3 {
		t.Fatalf("me: %v", me)
	}
	if strings.Contains(string(r.body), "hash") || h.cookie["nx_rt"] == "" {
		t.Fatalf("login body or cookie: %s %v", r.body, h.cookie)
	}
	access := r.json(t)["accessToken"].(string)

	// Refresh rotates the cookie; an immediate replay of the previous cookie is a race, not theft.
	old := h.cookie["nx_rt"]
	r = h.do("POST", "/v1/auth/refresh", nil, nil)
	if r.status != 200 || h.cookie["nx_rt"] == old || r.json(t)["user"].(map[string]any)["email"] != email {
		t.Fatalf("refresh: %d %s", r.status, r.body)
	}
	newCookie := h.cookie["nx_rt"]
	h.cookie["nx_rt"] = old
	if r := h.do("POST", "/v1/auth/refresh", nil, nil); r.status != 409 || r.json(t)["code"] != "refresh_race" {
		t.Fatalf("replay within grace: %d %s", r.status, r.body)
	}
	h.cookie["nx_rt"] = newCookie

	// Logout revokes the session; the access token stops working immediately.
	if r := h.do("POST", "/v1/auth/logout", nil, bearer(access)); r.status != 204 || h.cookie["nx_rt"] != "" {
		t.Fatalf("logout: %d %s", r.status, r.body)
	}
	if r := h.do("GET", "/v1/auth/sessions", nil, bearer(access)); r.status != 401 {
		t.Fatalf("revoked token: %d", r.status)
	}
}

func TestRequestValidationAndRouting(t *testing.T) {
	h := newHarness(t)
	// Missing required field: rejected by the OpenAPI validator without leaking the reason.
	r := h.do("POST", "/v1/auth/login", map[string]string{"email": "x"}, nil)
	if r.status != 400 || r.json(t)["code"] != "bad_request" || strings.Contains(string(r.body), "password") {
		t.Fatalf("validation: %d %s", r.status, r.body)
	}
	if r := h.do("POST", "/v1/auth/login", []byte("{not json"), nil); r.status != 400 {
		t.Fatalf("bad json: %d", r.status)
	}
	if r := h.do("GET", "/v1/nope", nil, nil); r.status != 404 || r.json(t)["code"] != "not_found" {
		t.Fatalf("unknown v1 path: %d %s", r.status, r.body)
	}
	if r := h.do("PATCH", "/v1/auth/login", nil, nil); r.status != 404 && r.status != 405 {
		t.Fatalf("wrong method must be denied: %d %s", r.status, r.body)
	}
	// Cross-origin writes never reach the handlers.
	if r := h.do("POST", "/v1/auth/logout", nil, map[string]string{"Origin": "https://evil.example"}); r.status != 403 || r.json(t)["code"] != "cross_origin_denied" {
		t.Fatalf("cross-origin: %d %s", r.status, r.body)
	}
	// Security headers are present on API responses.
	if r := h.do("POST", "/v1/auth/refresh", nil, nil); r.header.Get("Cache-Control") != "no-store" || r.header.Get("X-Content-Type-Options") != "nosniff" {
		t.Fatalf("headers: %v", r.header)
	}
}

func TestMultiDeviceSessionsRevocation(t *testing.T) {
	h := newHarness(t)
	a1 := h.onboard()
	other := h.sibling()
	r := other.login(email, password)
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
	a3 := third.mustLogin(email, password)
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
	h := newHarness(t)
	access := h.onboard()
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

// sibling returns a second "browser" (empty cookie jar) talking to the same gateway.
func (h *harness) sibling() *harness {
	c := *h
	c.cookie = map[string]string{}
	return &c
}
