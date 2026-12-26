package server

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/coder/websocket"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

func userID(t *testing.T, h *harness, admin, mail string) string {
	t.Helper()
	for _, it := range h.do("GET", "/v1/users", nil, bearer(admin)).json(t)["items"].([]any) {
		if u := it.(map[string]any); u["email"] == mail {
			return u["id"].(string)
		}
	}
	t.Fatalf("no user %s", mail)
	return ""
}

// from signs in from another address.
func (h *harness) from(ip, mail, pass string) resp {
	h.t.Helper()
	return h.do("POST", "/v1/auth/login", map[string]any{"email": mail, "password": pass}, map[string]string{"CF-Connecting-IP": ip})
}

func TestLoginRefusalsLookTheSame(t *testing.T) {
	h := newHarness(t)
	admin := h.onboard()
	h.friend("mati@example.com")
	if r := h.do("PATCH", "/v1/users/"+userID(t, h, admin, "mati@example.com"), map[string]any{"active": false}, bearer(admin)); r.status != 200 {
		t.Fatalf("disable: %d", r.status)
	}
	answer := func(mail, pass string) string {
		r := h.sibling().login(mail, pass)
		body := r.json(t)
		delete(body, "requestId")
		return fmt.Sprint(r.status, body, r.header.Get("Retry-After"), r.header.Get("Set-Cookie"))
	}
	want := answer(email, "salah sekali")
	if !strings.Contains(want, "401") || !strings.Contains(want, "invalid_credentials") {
		t.Fatalf("wrong password: %s", want)
	}
	for _, c := range [][2]string{{"tidak-ada@example.com", "salah sekali"}, {"mati@example.com", friendPassword}, {"bukan email", "x"}, {"", ""}} {
		if got := answer(c[0], c[1]); got != want {
			t.Errorf("%s: %s, want %s", c[0], got, want)
		}
	}
	// The lock looks the same too, whether or not the email exists.
	for _, mail := range []string{email, "tidak-ada-2@example.com"} {
		status := 0
		for i := range 7 {
			status = h.sibling().from(fmt.Sprintf("203.0.113.%d", i), mail, "salah sekali").status
		}
		if status != 429 {
			t.Errorf("%s: %d after 7 failures", mail, status)
		}
	}
}

func TestLoginLocksAnEmailWithLongerWaits(t *testing.T) {
	h := newHarness(t)
	h.onboard()
	now := time.Now()
	h.svc.Users.Lockout.SetNowForTests(func() time.Time { return now })
	h.svc.Sessions.SetNowForTests(func() time.Time { return now })
	attacker := func(i int) resp { return h.sibling().from(fmt.Sprintf("198.51.100.%d", i), email, "tebakan salah") }
	for i := range 5 {
		if r := attacker(i); r.status != 401 {
			t.Fatalf("attempt %d: %d %s", i, r.status, r.body)
		}
	}
	for _, wait := range []time.Duration{30 * time.Second, time.Minute, 2 * time.Minute} {
		if r := attacker(9); r.status != 429 || r.header.Get("Retry-After") == "" || code(r) != "temporarily_locked" {
			t.Fatalf("must be locked: %d %s", r.status, r.body)
		}
		// Even the right password waits, from a browser that never signed in here.
		if r := h.sibling().from("192.0.2.1", email, password); r.status != 429 {
			t.Fatalf("right password while locked: %d", r.status)
		}
		now = now.Add(wait - time.Second)
		if r := attacker(10); r.status != 429 {
			t.Fatalf("unlocked before %v: %d", wait, r.status)
		}
		now = now.Add(2 * time.Second)
		if r := attacker(11); r.status != 401 {
			t.Fatalf("still locked after %v: %d", wait, r.status)
		}
	}
	// The owner's own browser signed in before, so it is counted separately and still gets in.
	if r := h.from("192.0.2.1", email, password); r.status != 200 {
		t.Fatalf("known browser: %d %s", r.status, r.body)
	}
	// It is not a free pass: its own guesses are limited too.
	for range 5 {
		if r := h.from("192.0.2.2", email, "tebakan salah"); r.status != 401 {
			t.Fatalf("known browser, wrong password: %d", r.status)
		}
	}
	if r := h.from("192.0.2.2", email, password); r.status != 429 {
		t.Fatalf("known browser after 5 failures: %d", r.status)
	}
	rows, _ := h.st.ListAudit(context.Background(), db.ListAuditParams{PageLimit: 100})
	seen := map[string]int{}
	for _, a := range rows {
		seen[a.Action+" "+a.Outcome]++
	}
	if seen[audit.ActionLogin+" "+audit.Failure] != 13 || seen[audit.ActionLockout+" "+audit.Denied] < 7 {
		t.Fatalf("audit: %v", seen)
	}
}

func TestLoginLocksAnAddressAcrossEmails(t *testing.T) {
	h := newHarness(t)
	h.onboard()
	for i := range 20 {
		if r := h.sibling().from("198.51.100.7", fmt.Sprintf("orang%d@example.com", i), "tebakan salah"); r.status != 401 {
			t.Fatalf("attempt %d: %d", i, r.status)
		}
	}
	if r := h.sibling().from("198.51.100.7", email, password); r.status != 429 {
		t.Fatalf("the address must be locked: %d", r.status)
	}
	if r := h.sibling().from("198.51.100.8", email, password); r.status != 200 {
		t.Fatalf("other addresses must still work: %d %s", r.status, r.body)
	}
}

func TestGuessesSentTogetherAllCount(t *testing.T) {
	h := newHarness(t)
	h.onboard()
	var wg sync.WaitGroup
	var mu sync.Mutex
	got := map[int]int{}
	for i := range 30 {
		wg.Go(func() {
			r := h.sibling().from(fmt.Sprintf("203.0.113.%d", i), email, "tebakan salah")
			mu.Lock()
			got[r.status]++
			mu.Unlock()
		})
	}
	wg.Wait()
	// Two passwords are checked at the same time, so at most one more than the limit slips through.
	if got[401] < 5 || got[401] > 6 || got[401]+got[429] != 30 {
		t.Fatalf("answers: %v", got)
	}
}

func TestLoginCookiesAreHardened(t *testing.T) {
	h := newHarness(t)
	h.onboard()
	r := h.sibling().login(email, password)
	cookies := (&http.Response{Header: r.header}).Cookies()
	if len(cookies) != 2 {
		t.Fatalf("cookies: %v", cookies)
	}
	for _, c := range cookies {
		if !c.HttpOnly || !c.Secure || c.SameSite != http.SameSiteStrictMode || c.Path != "/v1/auth" {
			t.Errorf("%s must be HttpOnly, Secure and Strict on /v1/auth: %+v", c.Name, c)
		}
	}
	// The marker of a known browser does not open anything by itself.
	b := h.sibling()
	b.cookie["nx_dev"] = h.cookie["nx_dev"]
	if r := b.do("POST", "/v1/auth/refresh", nil, nil); r.status != 401 {
		t.Fatalf("refresh with only the marker: %d", r.status)
	}
}

func TestUsersCannotTouchEachOthersSessions(t *testing.T) {
	h := newHarness(t)
	admin := h.onboard()
	a, accessA := h.friend("a@example.com")
	b, accessB := h.friend("b@example.com")
	list := func(c *harness, access string) []any {
		return c.do("GET", "/v1/auth/sessions", nil, bearer(access)).json(t)["items"].([]any)
	}
	items := list(a, accessA)
	if len(items) != 1 {
		t.Fatalf("a user sees only their own sessions: %v", items)
	}
	id := items[0].(map[string]any)["id"].(string)
	for _, access := range []string{accessB, admin} {
		if r := b.do("DELETE", "/v1/auth/sessions/"+id, nil, bearer(access)); r.status != 404 {
			t.Fatalf("revoking somebody else's session: %d", r.status)
		}
	}
	if r := b.do("DELETE", "/v1/auth/sessions", nil, bearer(accessB)); r.status != 204 {
		t.Fatalf("revoke all: %d", r.status)
	}
	if len(list(a, accessA)) != 1 || len(list(h, admin)) != 1 {
		t.Fatal("revoking all must stay within one user")
	}
}

func TestDisablingAndResettingEndSessionsAtOnce(t *testing.T) {
	h := newHarness(t)
	admin := h.onboard()
	const mail = "teman@example.com"
	friend, access := h.friend(mail)
	id := userID(t, h, admin, mail)
	dead := func(step string) {
		t.Helper()
		if r := friend.do("GET", "/v1/auth/sessions", nil, bearer(access)); r.status != 401 {
			t.Fatalf("%s: access token still works: %d", step, r.status)
		}
		if r := friend.do("POST", "/v1/auth/refresh", nil, nil); r.status != 401 {
			t.Fatalf("%s: refresh still works: %d", step, r.status)
		}
	}
	patch := func(body map[string]any) resp { return h.do("PATCH", "/v1/users/"+id, body, bearer(admin)) }

	if r := patch(map[string]any{"active": false}); r.status != 200 || r.json(t)["active"] != false {
		t.Fatalf("disable: %d %s", r.status, r.body)
	}
	dead("disabled")
	if r := friend.login(mail, friendPassword); r.status != 401 {
		t.Fatalf("a disabled user signed in: %d", r.status)
	}
	if r := patch(map[string]any{"active": true, "name": "Budi"}); r.status != 200 || r.json(t)["name"] != "Budi" {
		t.Fatalf("enable: %d %s", r.status, r.body)
	}
	dead("enabled again: old sessions stay closed")
	access = friend.mustLogin(mail, friendPassword)

	const next = "kata sandi pengganti"
	if r := h.do("PUT", "/v1/users/"+id+"/password", map[string]any{"password": next}, bearer(admin)); r.status != 204 {
		t.Fatalf("reset: %d %s", r.status, r.body)
	}
	dead("password reset")
	if r := friend.login(mail, friendPassword); r.status != 401 {
		t.Fatalf("old password: %d", r.status)
	}
	friend.mustLogin(mail, next)
}

func TestChangingOwnPassword(t *testing.T) {
	h := newHarness(t)
	h.onboard()
	const mail, next = "teman@example.com", "kata sandi yang baru"
	phone, phoneAccess := h.friend(mail)
	laptop := h.sibling()
	access := laptop.mustLogin(mail, friendPassword)
	change := func(current, want string) resp {
		return laptop.do("PUT", "/v1/auth/password", map[string]any{"currentPassword": current, "newPassword": want}, bearer(access))
	}
	if r := change("salah", next); r.status != 422 || code(r) != "wrong_password" {
		t.Fatalf("wrong current password: %d %s", r.status, r.body)
	}
	if r := change(friendPassword, "pendek"); r.status != 422 || code(r) != "password_length" {
		t.Fatalf("short password: %d %s", r.status, r.body)
	}
	if r := change(friendPassword, next); r.status != 204 {
		t.Fatalf("change: %d %s", r.status, r.body)
	}
	if r := laptop.do("GET", "/v1/auth/sessions", nil, bearer(access)); r.status != 200 {
		t.Fatalf("this session must stay: %d", r.status)
	}
	if r := phone.do("GET", "/v1/auth/sessions", nil, bearer(phoneAccess)); r.status != 401 {
		t.Fatalf("other sessions must end: %d", r.status)
	}
	// Guessing the current password from a stolen session is limited too.
	for range 5 {
		change("salah", next)
	}
	if r := change(next, "kata sandi lain lagi"); r.status != 429 {
		t.Fatalf("after 5 wrong guesses: %d", r.status)
	}
}

func TestAdminManagesUsers(t *testing.T) {
	h := newHarness(t)
	admin := h.onboard()
	hdr := bearer(admin)
	create := func(mail, pass string, bots ...string) resp {
		return h.do("POST", "/v1/users", map[string]any{"email": mail, "name": "", "password": pass, "bots": append([]string{}, bots...)}, hdr)
	}
	r := create(" Budi@Example.com ", friendPassword, "mm_hunter")
	if u := r.json(t); r.status != 201 || u["email"] != "budi@example.com" || u["name"] != "budi" || u["role"] != "user" || u["active"] != true || u["lastSeenAt"] != nil {
		t.Fatalf("create: %d %s", r.status, r.body)
	}
	for want, r := range map[string]resp{
		"email_taken":     create("budi@example.com", friendPassword),
		"invalid_email":   create("Budi <budi2@example.com>", friendPassword),
		"password_length": create("budi2@example.com", "pendek"),
		"bad_request":     create("budi3@example.com", friendPassword, "ai_autopilot"), // the AI bot is never handed out
	} {
		if code(r) != want {
			t.Errorf("want %s: %d %s", want, r.status, r.body)
		}
	}
	h.sibling().mustLogin("budi@example.com", friendPassword)
	list := h.do("GET", "/v1/users", nil, hdr)
	items := list.json(t)["items"].([]any)
	if len(items) != 2 || items[0].(map[string]any)["role"] != "admin" || items[1].(map[string]any)["lastSeenAt"] == nil {
		t.Fatalf("list: %s", list.body)
	}
	if strings.Contains(string(list.body), "argon2") || strings.Contains(string(list.body), "assword") {
		t.Fatalf("the list must not carry password data: %s", list.body)
	}
	// Admins are changed on the server only, so a stolen admin session cannot take the account over.
	self := items[0].(map[string]any)["id"].(string)
	if r := h.do("PATCH", "/v1/users/"+self, map[string]any{"active": false}, hdr); code(r) != "admin_managed_on_server" {
		t.Fatalf("disable admin: %d %s", r.status, r.body)
	}
	if r := h.do("PUT", "/v1/users/"+self+"/password", map[string]any{"password": friendPassword}, hdr); code(r) != "admin_managed_on_server" {
		t.Fatalf("reset admin: %d %s", r.status, r.body)
	}
	if r := h.do("PATCH", "/v1/users/"+someID, map[string]any{"active": false}, hdr); r.status != 404 {
		t.Fatalf("unknown user: %d", r.status)
	}
	if r := h.do("PATCH", "/v1/users/"+self, map[string]any{"role": "user"}, hdr); r.status != 400 {
		t.Fatalf("the role cannot be changed: %d", r.status)
	}
	rows, _ := h.st.ListAudit(context.Background(), db.ListAuditParams{PageLimit: 50})
	for _, a := range rows {
		if strings.Contains(a.Detail, friendPassword) {
			t.Fatalf("audit holds a password: %+v", a)
		}
	}
}

func TestAdminCommandCreatesAndResets(t *testing.T) {
	ctx := context.Background()
	h := newHarness(t)
	access := h.onboard()
	const next = "kata sandi admin baru"
	if created, err := h.svc.Users.EnsureAdmin(ctx, email, "", next); err != nil || created {
		t.Fatalf("reset: %v %v", created, err)
	}
	if r := h.do("GET", "/v1/users", nil, bearer(access)); r.status != 401 {
		t.Fatalf("a reset must end old sessions: %d", r.status)
	}
	h.mustLogin(email, next)
	h.friend("teman@example.com")
	if _, err := h.svc.Users.EnsureAdmin(ctx, "teman@example.com", "", next); err == nil {
		t.Fatal("the command must not turn a user into an admin")
	}
}

func TestOpenPriceStreamEndsWithTheSession(t *testing.T) {
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/trading/ws" {
			_, _ = w.Write([]byte(`{}`))
			return
		}
		c, err := websocket.Accept(w, r, nil)
		if err != nil {
			return
		}
		defer func() { _ = c.CloseNow() }()
		_ = c.Write(r.Context(), websocket.MessageText, []byte(`{"type":"tick"}`))
		_, _, _ = c.Read(r.Context())
	}))
	t.Cleanup(engine.Close)
	h := newTradingHarness(t, engine.URL)
	access := h.onboard()
	ticket := h.do("POST", "/v1/trading/ws-ticket", nil, bearer(access)).json(t)["ticket"].(string)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	c, _, err := websocket.Dial(ctx, "ws"+strings.TrimPrefix(h.srv.URL, "http")+"/v1/trading/ws?ticket="+ticket, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = c.CloseNow() }()
	if _, _, err := c.Read(ctx); err != nil {
		t.Fatalf("first message: %v", err)
	}
	if r := h.do("POST", "/v1/auth/logout", nil, bearer(access)); r.status != 204 {
		t.Fatalf("logout: %d", r.status)
	}
	if _, _, err := c.Read(ctx); err == nil || ctx.Err() != nil {
		t.Fatalf("the stream must end after logout: %v", err)
	}
}
