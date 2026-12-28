package server

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/http/httputil"
	"net/url"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax/wafake"
)

// waFailingProxy sits in front of wafake and rejects sends to chat with an error that quotes the chat id.
func waFailingProxy(t *testing.T, upstream, chat string) *httptest.Server {
	t.Helper()
	u, _ := url.Parse(upstream)
	rp := httputil.NewSingleHostReverseProxy(u)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost && strings.Contains(r.URL.Path, "/messages") {
			b, _ := io.ReadAll(r.Body)
			r.Body = io.NopCloser(bytes.NewReader(b))
			r.ContentLength = int64(len(b))
			if strings.Contains(string(b), chat) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusUnprocessableEntity)
				_, _ = w.Write([]byte(`{"message":"chat ` + chat + ` tidak terdaftar di WhatsApp"}`))
				return
			}
		}
		rp.ServeHTTP(w, r)
	}))
	t.Cleanup(srv.Close)
	return srv
}

// composerEcho rewrites the deterministic draft line by line and keeps every number (adaptive composer).
type composerEcho struct {
	mu    sync.Mutex
	calls int
	drop  bool // drop the numbers: the validator must reject this rewrite
}

func (c *composerEcho) Invoke(_ context.Context, role string, req tradingx.AIRouterRequest) (tradingx.AIRouterResult, error) {
	c.mu.Lock()
	c.calls++
	c.mu.Unlock()
	var in struct {
		Draft string `json:"deterministicDraft"`
	}
	_ = json.Unmarshal([]byte(req.UserPayload), &in)
	lines := strings.Split(in.Draft, "\n")
	out := []string{"✅ *Desk: posisi ditutup*"}
	for _, l := range lines[1:] {
		l = strings.TrimSpace(strings.Map(func(r rune) rune {
			if r >= 0x1F000 && r <= 0x1FAFF || r >= 0x2600 && r <= 0x27BF { // satu simbol status saja
				return -1
			}
			return r
		}, strings.TrimPrefix(l, "•")))
		if l != "" {
			out = append(out, l)
		}
	}
	text := strings.Join(out, "\n")
	if c.drop {
		text = "✅ Posisi ditutup dengan profit."
	}
	return tradingx.AIRouterResult{AIRouterRuntimeResult: tradingx.AIRouterRuntimeResult{Content: text, ModelName: "fake-composer"}}, nil
}

// engineOf sends a request the way the engine of userID does.
func (h *harness) engineOf(userID, method, path, body string) *httptest.ResponseRecorder {
	h.wired.TradingEgressProxy.SetIdentify(func(got string) (string, bool) { return userID, got == "engine" })
	req := httptest.NewRequest(method, path, strings.NewReader(body))
	req.Header.Set("Authorization", "Bearer engine")
	rec := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(rec, req)
	return rec
}

func (h *harness) userID(mail string) string {
	h.t.Helper()
	u, err := h.st.GetUserByEmail(context.Background(), mail)
	if err != nil {
		h.t.Fatal(err)
	}
	return u.ID
}

const eventPath = "/internal/trading/notifications/event"

// TestNotificationsReachOnlyTheOwnerOfTheAccount: every event goes to the number of the user whose engine sent it.
func TestNotificationsReachOnlyTheOwnerOfTheAccount(t *testing.T) {
	sink := &lockedBuffer{}
	testLogSink = sink
	t.Cleanup(func() { testLogSink = nil })
	h := newHarness(t)
	adminHdr := bearer(h.onboard())
	fake := h.whatsApp()
	dewi, dewiAccess := h.friend("dewi@example.com", "mm_hunter")
	budi, budiAccess := h.friend("budi@example.com")
	dewiHdr, budiHdr := bearer(dewiAccess), bearer(budiAccess)

	all := []string{"execution", "ratchet", "audit_cooldown", "system_health", "daily_report", "alarm"}
	h.notify(adminHdr, "081100000001", all...)
	dewi.notify(dewiHdr, "0811-0000-0002", "execution", "system_health")
	budi.notify(budiHdr, "+62 811 0000 0003", "execution")
	ids := map[string]string{"admin": h.userID(email), "dewi": h.userID("dewi@example.com"), "budi": h.userID("budi@example.com")}
	chats := map[string]string{"admin": "6281100000001@c.us", "dewi": "6281100000002@c.us", "budi": "6281100000003@c.us"}
	sent := func() map[string]int {
		out := map[string]int{}
		for who, chat := range chats {
			out[who] = len(fake.Sent("main", chat))
		}
		return out
	}

	for who, id := range ids {
		before := sent()
		// The account named in the body belongs to nobody here and changes nothing about who is told.
		rec := h.engineOf(id, "POST", eventPath, `{"event":"position_closed","mode":"real","instrument":"XAUUSD","side":"sell","volume":"0.05","netPnl":"5.25","currency":"USD","accountId":"milik-orang-lain"}`)
		if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"sentCount":1`) {
			t.Fatalf("%s: %d %s", who, rec.Code, rec.Body)
		}
		for other, n := range sent() {
			want := before[other]
			if other == who {
				want++
			}
			if n != want {
				t.Errorf("an event of %s: %s got %d messages, want %d", who, other, n-before[other], want-before[other])
			}
		}
	}
	// All WhatsApp notifications include the public /tamu guest chart link at the end.
	if msg := fake.Sent("main", chats["admin"])[0]; !strings.Contains(msg, "/tamu") || !strings.Contains(msg, "5.25") {
		t.Errorf("admin: %s", msg)
	}
	if msg := fake.Sent("main", chats["dewi"])[0]; !strings.Contains(msg, "/tamu") || !strings.Contains(msg, "5.25") {
		t.Errorf("dewi: %s", msg)
	}

	// Categories are chosen by each user.
	before := sent()
	reject := `{"event":"order_rejected","severity":"warning","instrument":"XAUUSD","reason":"uji"}`
	if rec := h.engineOf(ids["dewi"], "POST", eventPath, reject); rec.Code != http.StatusOK {
		t.Fatalf("dewi wants system_health: %d", rec.Code)
	}
	if rec := h.engineOf(ids["budi"], "POST", eventPath, reject); rec.Code != http.StatusNoContent {
		t.Fatalf("budi does not: %d", rec.Code)
	}
	if now := sent(); now["dewi"] != before["dewi"]+1 || now["budi"] != before["budi"] || now["admin"] != before["admin"] {
		t.Fatalf("categories: %v -> %v", before, now)
	}

	// Everybody reads their own settings and events, and nothing about the others or about OpenWA.
	views := map[string]struct {
		h   *harness
		hdr map[string]string
	}{"admin": {h, adminHdr}, "dewi": {dewi, dewiHdr}, "budi": {budi, budiHdr}}
	for who, v := range views {
		cfg := v.h.do("GET", "/v1/trading/notifications/config", nil, v.hdr)
		events := v.h.do("GET", "/v1/trading/events?limit=50", nil, v.hdr)
		body := string(cfg.body) + string(events.body)
		for other, chat := range chats {
			if number, _, _ := strings.Cut(chat, "@"); strings.Contains(string(cfg.body), number) != (other == who) {
				t.Errorf("%s and the number of %s: %s", who, other, cfg.body)
			}
		}
		if strings.Contains(string(events.body), "62811000") || strings.Contains(body, fake.URL) {
			t.Errorf("%s reads too much: %s", who, body)
		}
		var list deskEventsListResponse
		if json.Unmarshal(events.body, &list); len(list.Events) != map[string]int{"admin": 1, "dewi": 2, "budi": 2}[who] {
			t.Errorf("%s sees %d events: %s", who, len(list.Events), events.body)
		}
		if got := strings.Contains(string(cfg.body), `"available":["execution","ratchet","audit_cooldown","system_health","daily_report","alarm"]`); got != (who == "admin") {
			t.Errorf("%s: only the AI Autopilot writes a daily report: %s", who, cfg.body)
		}
	}
	theirs, _, _ := tradingx.ListDeskEvents(owner.With(t.Context(), ids["budi"]), h.st.DB, tradingx.DeskEventQuery{})
	if r := dewi.do("GET", "/v1/trading/events/"+theirs[0].ID, nil, dewiHdr); r.status != http.StatusNotFound {
		t.Fatalf("an event of somebody else: %d %s", r.status, r.body)
	}

	// Off means off, for this user only.
	if r := dewi.do("PUT", "/v1/trading/notifications/config", map[string]any{"enabled": false, "number": "081100000002", "categories": all[:1]}, dewiHdr); r.status != 200 {
		t.Fatalf("off: %d %s", r.status, r.body)
	}
	before = sent()
	h.engineOf(ids["dewi"], "POST", eventPath, closePayload)
	h.engineOf(ids["budi"], "POST", eventPath, closePayload)
	if now := sent(); now["dewi"] != before["dewi"] || now["budi"] != before["budi"]+1 {
		t.Fatalf("off: %v -> %v", before, now)
	}
	for _, chat := range chats {
		if number, _, _ := strings.Cut(chat, "@"); strings.Contains(sink.String(), number) {
			t.Errorf("the log holds a full number: %s", number)
		}
	}
}

func TestNotificationTestMessage(t *testing.T) {
	h := newHarness(t)
	h.onboard()
	c, access := h.friend("dewi@example.com")
	hdr := bearer(access)
	try := func() resp {
		return c.do("POST", "/v1/trading/notifications/test", map[string]any{"number": "081199999999"}, hdr)
	}

	if r := try(); r.status != 400 || code(r) != "notification_number_missing" {
		t.Fatalf("no number: %d %s", r.status, r.body)
	}
	if r := c.do("PUT", "/v1/trading/notifications/config", map[string]any{"enabled": true, "number": ""}, hdr); r.status != 400 || code(r) != "invalid_notification_settings" {
		t.Fatalf("on without a number: %d %s", r.status, r.body)
	}
	c.notify(hdr, "081100000002", "execution")
	if r := try(); r.status != 409 || code(r) != "whatsapp_not_connected" {
		t.Fatalf("not connected: %d %s", r.status, r.body)
	}
	fake := h.whatsApp()
	if r := c.do("GET", "/v1/trading/notifications/config", nil, hdr); r.json(t)["ready"] != true {
		t.Fatalf("ready: %s", r.body)
	}
	if r := try(); r.status != 200 {
		t.Fatalf("test: %d %s", r.status, r.body)
	}
	if mine, other := fake.Sent("main", "6281100000002@c.us"), fake.Sent("main", "6281199999999@c.us"); len(mine) != 1 || len(other) != 0 {
		t.Fatalf("only the stored number gets a test: %v %v", mine, other)
	}
	if r := try(); r.status != 429 || r.header.Get("Retry-After") == "" {
		t.Fatalf("a second test at once: %d %s", r.status, r.body)
	}
	clock := time.Now().Add(notifTestEvery + time.Second)
	h.feat.deskPipeline().tests.SetClock(func() time.Time { return clock })
	proxy := waFailingProxy(t, fake.URL, "6281100000002@c.us")
	if _, err := h.wired.WASvc.Connect(context.Background(), proxy.URL, wafake.Key, true); err != nil {
		t.Fatal(err)
	}
	if _, err := h.wired.WASvc.UseSession(context.Background(), "main"); err != nil {
		t.Fatal(err)
	}
	if r := try(); r.status != 502 || code(r) != waRefused || strings.Contains(string(r.body), "tidak terdaftar") {
		t.Fatalf("refused: %d %s", r.status, r.body)
	}
	// A failed event is stored, and says no more than that to the user.
	rec := h.engineOf(h.userID("dewi@example.com"), "POST", eventPath, closePayload)
	if rec.Code != 200 || !strings.Contains(rec.Body.String(), `"failedCount":1`) {
		t.Fatalf("failed event: %d %s", rec.Code, rec.Body)
	}
	events := string(c.do("GET", "/v1/trading/events", nil, hdr).body)
	if !strings.Contains(events, `"waDeliveryStatus":"failed"`) || !strings.Contains(events, waRefused) || strings.Contains(events, "tidak terdaftar") || strings.Contains(events, "6281100000002") {
		t.Fatalf("events: %s", events)
	}
}

// TestUsersNeverReachTheAI calls every route as a user, and sends events and AI requests from the engine of a user,
// while Hermes and the WhatsApp composer are on. Hermes must not see a single request.
func TestUsersNeverReachTheAI(t *testing.T) {
	var hits atomic.Int32
	hermes := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		hits.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"c1","model":"m","data":[{"id":"m"}],"choices":[{"message":{"role":"assistant","content":"OK"}}]}`))
	}))
	t.Cleanup(hermes.Close)
	engine := newSpyEngine(t)
	h := newTradingHarness(t, engine.URL)
	adminHdr := bearer(h.onboard())
	h.whatsApp()
	prof, err := h.wired.HermesSvc.Save(context.Background(), hermesx.Spec{
		Name: "Meja", Slug: "meja", BaseURL: hermes.URL, APIKey: "hermes-secret", AllowPrivate: true, DefaultModel: "m", IsDefault: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	if r := h.do("PUT", "/v1/trading/ai/config", map[string]any{"mode": "hermes", "hermesProfileId": prof.ID}, adminHdr); r.status != 200 {
		t.Fatalf("ai config: %d %s", r.status, r.body)
	}
	if r := h.do("PUT", "/v1/trading/events/settings", map[string]any{"composerEnabled": true, "sendInfoToWa": true}, adminHdr); r.status != 200 {
		t.Fatalf("composer: %d %s", r.status, r.body)
	}
	h.svc.HasEngine = func(context.Context, *db.User) (bool, error) { return true, nil }
	h.friend("dewi@example.com", "mm_hunter", "trend_runner")
	all := []string{"execution", "ratchet", "audit_cooldown", "system_health"}
	id := h.userID("dewi@example.com")
	hits.Store(0)

	cases := accessCases(t)
	paths := []string{"POST /v1/hermes/profiles/" + prof.ID + "/test", "GET /v1/hermes/profiles/" + prof.ID + "/models", "POST /v1/trading/ai/test"}
	for _, p := range paths {
		method, path, _ := strings.Cut(p, " ")
		cases = append(cases, accessCase{method: method, path: path, body: []byte(`{}`)})
	}
	for _, c := range cases {
		b := h.sibling()
		var body any
		if c.body != nil {
			body = c.body
		}
		b.do(c.method, c.path, body, bearer(b.mustLogin("dewi@example.com", friendPassword)))
		if n := hits.Swap(0); n > 0 {
			t.Errorf("%s %s reached Hermes", c.method, c.path)
		}
	}
	b := h.sibling()
	b.notify(bearer(b.mustLogin("dewi@example.com", friendPassword)), "081100000002", all...)
	for _, p := range []string{"advise", "chat/stream", "lain"} {
		if rec := h.engineOf(id, "POST", "/internal/trading/ai/"+p, `{"systemPrompt":"s","userPayload":"{}","messages":[{"role":"user","content":"hi"}]}`); rec.Code != http.StatusForbidden {
			t.Errorf("%s from the engine of a user: %d", p, rec.Code)
		}
	}
	events := []string{closePayload, `{"event":"position_opened","instrument":"XAUUSD","side":"buy"}`, `{"event":"sltp_modified","instrument":"XAUUSD","side":"buy"}`,
		`{"event":"cooldown_started","instrument":"XAUUSD"}`, `{"event":"feed_stale","severity":"info"}`, `{"event":"daily_journal"}`}
	for _, ev := range events {
		rec := h.engineOf(id, "POST", eventPath, ev)
		if want := !strings.Contains(ev, "daily_journal"); (rec.Code == 200) != want {
			t.Errorf("%s: %d %s", ev, rec.Code, rec.Body)
		}
	}
	if n := hits.Load(); n > 0 {
		t.Errorf("events of a user made %d calls to Hermes", n)
	}

	// The same event of the admin does use the composer, so the test above would have seen a call.
	h.notify(adminHdr, "081100000001", all...)
	h.engineOf(h.userID(email), "POST", eventPath, closePayload)
	for deadline := time.Now().Add(5 * time.Second); hits.Load() == 0; time.Sleep(20 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the composer of the admin never ran")
		}
	}
}

func TestComposerTextIsCheckedBeforeItIsSent(t *testing.T) {
	h := newHarness(t)
	hdr := bearer(h.onboard())
	fake := h.whatsApp()
	h.notify(hdr, "081100000001", "execution")
	echo := &composerEcho{}
	h.feat.deskPipeline().composer.LLM = echo
	if res := h.do("PUT", "/v1/trading/events/settings", map[string]any{"composerEnabled": true}, hdr); res.status != http.StatusOK {
		t.Fatalf("settings: %d", res.status)
	}
	last := func() string {
		msgs := fake.Sent("main", "6281100000001@c.us")
		return msgs[len(msgs)-1]
	}
	_, _, id := fireDesk(h, closePayload)
	if ev := waitDelivery(t, h, id, tradingx.DeliverySent); ev.Composer != "llm:fake-composer" || !strings.HasPrefix(last(), "✅ *Desk: posisi ditutup*") || !strings.Contains(last(), "0.05") {
		t.Fatalf("composer %q sent %q", ev.Composer, last())
	}
	echo.drop = true
	_, _, id = fireDesk(h, closePayload)
	if ev := waitDelivery(t, h, id, tradingx.DeliverySent); ev.Composer != "deterministic" || !strings.Contains(string(ev.WADeliveryDetail), "missing number") || !strings.Contains(last(), "0.05") {
		t.Fatalf("a text without its numbers: %q %s %s", ev.Composer, ev.WADeliveryDetail, last())
	}
}

// TestDeskEventFreeTextSecretsAreMasked sends an engine event whose free text quotes secrets, a phone, a session
// JWT and an MCP token: WhatsApp text, desk event API and logs must carry only masked values.
func TestDeskEventFreeTextSecretsAreMasked(t *testing.T) {
	sink := &lockedBuffer{}
	testLogSink = sink
	t.Cleanup(func() { testLogSink = nil })
	h, hdr, p := deskSetup(t)
	var got []string
	p.send = func(_ context.Context, _, text string) string {
		got = append(got, text)
		return ""
	}
	jwt := "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJvd25lciJ9.c2lnbmF0dXJlLXBhbHN1"
	payload, _ := json.Marshal(map[string]any{
		"event": "order_rejected", "severity": "warning", "instrument": "XAUUSD",
		"reason":    "Broker menolak. Hubungi 081234567890 atau 6289911112222@c.us. Sesi " + jwt + ". Authorization: Bearer abcdefgh12345678",
		"apiKey":    "EXN-RAW-KEY-123",
		"apiSecret": "EXN-RAW-SECRET-456",
	})
	code, _, id := fireDesk(h, string(payload))
	if code != http.StatusOK {
		t.Fatalf("code %d", code)
	}
	waitDelivery(t, h, id, tradingx.DeliverySent)
	evs := h.do("GET", "/v1/trading/events?limit=10", nil, hdr)
	all := strings.Join(got, "\n") + "\n" + string(evs.body) + "\n" + sink.String()
	for _, bad := range []string{"081234567890", "6281234567890", "6289911112222", jwt, "abcdefgh12345678", "EXN-RAW-KEY-123", "EXN-RAW-SECRET-456"} {
		if strings.Contains(all, bad) {
			t.Fatalf("bocor %q:\nWA=%v\nAPI=%s", bad, got, evs.body)
		}
	}
	if len(got) != 1 || !strings.Contains(got[0], "+62 812-••••-7890") {
		t.Fatalf("WA tanpa nomor tersamar: %v", got)
	}
}
