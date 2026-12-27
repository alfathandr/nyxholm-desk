package server

import (
	"context"
	"fmt"
	"regexp"
	"strings"
	"sync"
	"testing"
	"time"
)

const newPassword = "kata sandi yang baru"

func signUp(h *harness, ip, mail, phone string) resp {
	h.t.Helper()
	return h.do("POST", "/v1/auth/register", map[string]any{"email": mail, "name": "Orang", "password": password, "phone": phone},
		map[string]string{"CF-Connecting-IP": ip})
}

func TestFirstAccountIsTheAdminAndLaterOnesAreUsers(t *testing.T) {
	h := newHarness(t)
	h.whatsApp()
	for _, c := range []struct {
		mail, pass, phone, want string
	}{
		{"bukan email", password, "081234567890", "invalid_email"},
		{"a@example.com", "pendek", "081234567890", "password_length"},
		{"a@example.com", password, "halo", "invalid_phone"},
		{"a@example.com", password, "", "invalid_phone"},
	} {
		body := map[string]any{"email": c.mail, "name": "x", "password": c.pass, "phone": c.phone}
		if r := h.do("POST", "/v1/auth/register", body, nil); r.status != 422 || code(r) != c.want {
			t.Errorf("%v: %d %s", c, r.status, r.body)
		}
	}
	r := signUp(h, "203.0.113.1", " Pertama@Example.com ", "0812-3456-7890")
	if r.status != 200 {
		t.Fatalf("register: %d %s", r.status, r.body)
	}
	me := r.json(t)["user"].(map[string]any)
	if me["role"] != "admin" || me["email"] != "pertama@example.com" || len(me["bots"].([]any)) != 2 {
		t.Fatalf("first: %v", me)
	}
	if strings.Contains(string(r.body), "81234567890") || me["phone"] == "" || h.cookie["nx_rt"] == "" {
		t.Fatalf("number not masked, or no session: %s", r.body)
	}
	admin := bearer(r.json(t)["accessToken"].(string))
	if r := h.do("GET", "/v1/users", nil, admin); r.status != 200 {
		t.Fatalf("the first account must reach the admin pages: %d", r.status)
	}

	second := h.sibling()
	r = signUp(second, "203.0.113.2", "kedua@example.com", "+62 857 1111 2222")
	me = r.json(t)["user"].(map[string]any)
	if r.status != 200 || me["role"] != "user" || len(me["bots"].([]any)) != 0 {
		t.Fatalf("second: %d %s", r.status, r.body)
	}
	user := bearer(r.json(t)["accessToken"].(string))
	if r := second.do("GET", "/v1/users", nil, user); r.status != 403 {
		t.Fatalf("the second account must not reach the admin pages: %d", r.status)
	}
	// The OpenWA of the admin serves everybody: notifications are on, to the number of the account itself.
	cfg := second.do("GET", "/v1/trading/notifications/config", nil, user).json(t)
	got := cfg["config"].(map[string]any)
	if cfg["ready"] != true || got["enabled"] != true || got["number"] != "6285711112222" {
		t.Fatalf("notifications: %v", cfg)
	}
	if r := signUp(h.sibling(), "203.0.113.3", "KEDUA@example.com", "081200000000"); r.status != 409 || code(r) != "email_taken" {
		t.Fatalf("same email: %d %s", r.status, r.body)
	}
}

func TestOnlyOneOfManyTogetherBecomesAdmin(t *testing.T) {
	h := newHarness(t)
	var wg sync.WaitGroup
	for i := range 12 {
		wg.Go(func() {
			if r := signUp(h.sibling(), fmt.Sprintf("203.0.113.%d", i), fmt.Sprintf("orang%d@example.com", i), "081234567890"); r.status != 200 {
				t.Errorf("register: %d %s", r.status, r.body)
			}
		})
	}
	wg.Wait()
	var admins, all int
	if err := h.st.DB.QueryRow(`SELECT COUNT(*) FILTER (WHERE role = 'admin'), COUNT(*) FROM users`).Scan(&admins, &all); err != nil {
		t.Fatal(err)
	}
	if admins != 1 || all != 12 {
		t.Fatalf("%d admins of %d", admins, all)
	}
}

func TestSigningUpIsLimitedPerAddress(t *testing.T) {
	h := newHarness(t)
	h.onboard()
	for i := range 5 {
		if r := signUp(h.sibling(), "198.51.100.7", fmt.Sprintf("orang%d@example.com", i), "081234567890"); r.status != 200 {
			t.Fatalf("%d: %d %s", i, r.status, r.body)
		}
	}
	r := signUp(h.sibling(), "198.51.100.7", "lagi@example.com", "081234567890")
	if r.status != 429 || r.header.Get("Retry-After") == "" {
		t.Fatalf("6th: %d %s", r.status, r.body)
	}
	if r := signUp(h.sibling(), "198.51.100.8", "lagi@example.com", "081234567890"); r.status != 200 {
		t.Fatalf("other address: %d", r.status)
	}
}

// inbox records the messages of the fake OpenWA instead of sending them.
type inbox struct {
	mu   sync.Mutex
	sent map[string][]string
}

func (h *harness) inbox() *inbox {
	h.whatsApp()
	in := &inbox{sent: map[string][]string{}}
	h.svc.SendWhatsApp = func(_ context.Context, number, text string) string {
		in.mu.Lock()
		defer in.mu.Unlock()
		in.sent[number] = append(in.sent[number], text)
		return ""
	}
	return in
}

var sixDigits = regexp.MustCompile(`\b\d{6}\b`)

// askCode asks for a code and returns the one that arrived at number, "" for none.
func askCode(h *harness, in *inbox, mail, number string) string {
	h.t.Helper()
	in.mu.Lock()
	before := len(in.sent[number])
	in.mu.Unlock()
	if r := h.do("POST", "/v1/auth/password/code", map[string]any{"email": mail}, nil); r.status != 202 || len(r.body) != 0 {
		h.t.Fatalf("code for %s: %d %s", mail, r.status, r.body)
	}
	h.svc.WaitSent()
	in.mu.Lock()
	defer in.mu.Unlock()
	if got := in.sent[number]; len(got) > before {
		return sixDigits.FindString(got[len(got)-1])
	}
	return ""
}

func reset(h *harness, mail, code, pass string) resp {
	h.t.Helper()
	return h.do("POST", "/v1/auth/password/reset", map[string]any{"email": mail, "code": code, "newPassword": pass}, nil)
}

func TestForgottenPasswordIsResetByWhatsApp(t *testing.T) {
	h := newHarness(t)
	in := h.inbox()
	const mail, number = "a@example.com", "6281234567890"
	access := signUp(h, "203.0.113.1", mail, "081234567890").json(t)["accessToken"].(string)
	other := h.sibling()

	if got := askCode(other, in, "tidak-ada@example.com", number); got != "" {
		t.Fatal("a code for an unknown email")
	}
	right := askCode(other, in, mail, number)
	wrong := "000000"
	if right == wrong {
		wrong = "111111"
	}
	unknown, bad := reset(other, "tidak-ada@example.com", right, newPassword), reset(other, mail, wrong, newPassword)
	if unknown.status != 422 || code(unknown) != "wrong_code" || code(bad) != "wrong_code" {
		t.Fatalf("refusals must look the same: %s / %s", unknown.body, bad.body)
	}
	if r := reset(other, mail, right, "pendek"); code(r) != "password_length" {
		t.Fatalf("short: %s", r.body)
	}
	if r := reset(other, mail, " "+right+" ", newPassword); r.status != 204 {
		t.Fatalf("reset: %d %s", r.status, r.body)
	}
	if r := reset(other, mail, right, newPassword); code(r) != "wrong_code" {
		t.Fatalf("a code works once: %d %s", r.status, r.body)
	}
	if r := h.do("GET", "/v1/auth/sessions", nil, bearer(access)); r.status != 401 {
		t.Fatalf("old sessions must end: %d", r.status)
	}
	if r := other.login(mail, password); r.status != 401 {
		t.Fatalf("old password: %d", r.status)
	}
	other.mustLogin(mail, newPassword)
	var stored string
	_ = h.st.DB.QueryRow(`SELECT COALESCE(string_agg(detail || action, ' '), '') FROM audit`).Scan(&stored)
	if strings.Contains(stored, right) || strings.Contains(stored, number) {
		t.Fatal("the code or the number is in the audit")
	}
}

func TestCodesExpireAndCannotBeGuessed(t *testing.T) {
	h := newHarness(t)
	in := h.inbox()
	now := time.Now()
	h.svc.Sessions.SetNowForTests(func() time.Time { return now })
	const mail, number = "a@example.com", "6281234567890"
	signUp(h, "203.0.113.1", mail, "081234567890")

	old := askCode(h, in, mail, number)
	now = now.Add(10 * time.Minute)
	if r := reset(h, mail, old, newPassword); code(r) != "wrong_code" {
		t.Fatalf("expired: %d %s", r.status, r.body)
	}
	right := askCode(h, in, mail, number)
	wrong := "000000"
	if right == wrong {
		wrong = "111111"
	}
	for range 5 {
		if r := reset(h, mail, wrong, newPassword); code(r) != "wrong_code" {
			t.Fatalf("guess: %d %s", r.status, r.body)
		}
	}
	if r := reset(h, mail, right, newPassword); code(r) != "wrong_code" {
		t.Fatalf("after five guesses the code must be gone: %d", r.status)
	}
	if askCode(h, in, mail, number) == "" {
		t.Fatal("third code of the hour")
	}
	if got := askCode(h, in, mail, number); got != "" {
		t.Fatal("a fourth code within the hour")
	}
}

func TestPasswordAndNumberInTheAccountPage(t *testing.T) {
	h := newHarness(t)
	in := h.inbox()
	access := bearer(h.onboard()) // made on the server: no number yet
	if got := askCode(h, in, email, ""); got != "" {
		t.Fatal("no number, no code")
	}
	change := func(phone, pass string) resp {
		return h.do("PUT", "/v1/auth/phone", map[string]any{"phone": phone, "currentPassword": pass}, access)
	}
	if r := change("081234567890", "salah sekali"); r.status != 422 || code(r) != "wrong_password" {
		t.Fatalf("wrong password: %d %s", r.status, r.body)
	}
	if r := change("081234567890", password); r.status != 200 || r.json(t)["phone"] == "" {
		t.Fatalf("number: %d %s", r.status, r.body)
	}
	got := askCode(h, in, email, "6281234567890")
	if r := h.do("PUT", "/v1/auth/password", map[string]any{"code": got, "newPassword": newPassword}, access); r.status != 204 {
		t.Fatalf("change by code: %d %s", r.status, r.body)
	}
	if r := h.do("GET", "/v1/auth/sessions", nil, access); r.status != 200 {
		t.Fatalf("this session must stay: %d", r.status)
	}
	h.sibling().mustLogin(email, newPassword)
	if r := h.do("PUT", "/v1/auth/password", map[string]any{"newPassword": newPassword}, access); code(r) != "wrong_password" {
		t.Fatalf("neither code nor password: %d %s", r.status, r.body)
	}
	// A code sent to the old number is void once the number changed, and notifications follow the number.
	got = askCode(h, in, email, "6281234567890")
	if r := change("085711112222", newPassword); r.status != 200 {
		t.Fatalf("new number: %d %s", r.status, r.body)
	}
	if r := reset(h.sibling(), email, got, password); code(r) != "wrong_code" {
		t.Fatalf("old code: %d %s", r.status, r.body)
	}
	cfg := h.do("GET", "/v1/trading/notifications/config", nil, access).json(t)["config"].(map[string]any)
	if cfg["number"] != "6285711112222" {
		t.Fatalf("notifications: %v", cfg)
	}
}

func TestNoCodeWithoutOpenWA(t *testing.T) {
	h := newHarness(t)
	h.onboard()
	for _, mail := range []string{email, "tidak-ada@example.com"} {
		r := h.do("POST", "/v1/auth/password/code", map[string]any{"email": mail}, nil)
		if r.status != 503 || code(r) != "whatsapp_not_connected" {
			t.Fatalf("%s: %d %s", mail, r.status, r.body)
		}
	}
}
