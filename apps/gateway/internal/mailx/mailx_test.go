package mailx

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/gapi"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/integrations"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

type call struct{ account, method, path, query, body string }

type fakeAPI struct {
	mu      sync.Mutex
	calls   []call
	respond func(c call) (*gapi.Response, error)
}

func (f *fakeAPI) Do(_ context.Context, q gapi.Request) (*gapi.Response, error) {
	c := call{q.Account, q.Method, q.Path, q.RawQuery, string(q.Body)}
	f.mu.Lock()
	f.calls = append(f.calls, c)
	f.mu.Unlock()
	if f.respond != nil {
		return f.respond(c)
	}
	return &gapi.Response{Status: 200, Body: []byte(`{}`)}, nil
}

type notes struct{ got []string }

func (n *notes) Notify(_ context.Context, kind, sev, title, body, _ string) {
	n.got = append(n.got, kind+"|"+sev+"|"+title+"|"+body)
}

type accts []integrations.Record

func (a accts) List(context.Context) ([]integrations.Record, error) { return a, nil }

func setup(t *testing.T) (*Service, *fakeAPI, *notes, *time.Time) {
	t.Helper()
	st, err := store.Open(context.Background(), t.TempDir()+"/m.db")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	env, _ := crypto.NewEnvelope(make([]byte, 32))
	api, n := &fakeAPI{}, &notes{}
	s := New(st.DB, env, api, n, accts{{ID: "acc1", Provider: integrations.ProviderGmail, Status: integrations.StatusOK}, {ID: "acc2", Provider: integrations.ProviderGmail, Status: integrations.StatusExpired}, {ID: "g", Provider: integrations.ProviderGoogle, Status: integrations.StatusOK}})
	now := time.Date(2026, 3, 11, 5, 0, 0, 0, time.UTC)
	s.Now = func() time.Time { return now }
	return s, api, n, &now
}

var raw = base64.RawURLEncoding.EncodeToString([]byte("From: a@b.c\r\nTo: d@e.f\r\nSubject: Hi\r\n\r\nBody"))

func TestUndoSendAndSealedQueue(t *testing.T) {
	ctx := context.Background()
	s, api, _, now := setup(t)
	id, err := s.Enqueue(ctx, "acc1", raw, "thr", "Hi", s.Now().Add(10*time.Second), false)
	if err != nil {
		t.Fatal(err)
	}
	var enc []byte
	_ = s.DB.QueryRow(`SELECT enc_raw FROM mail_outbox WHERE id=?`, id).Scan(&enc)
	if strings.Contains(string(enc), raw[:20]) {
		t.Fatal("queued messages must be sealed at rest")
	}
	if n, _ := s.SendDue(ctx); n != 0 || len(api.calls) != 0 {
		t.Fatal("nothing is due inside the undo window")
	}
	if err := s.Cancel(ctx, id); err != nil {
		t.Fatal(err)
	}
	*now = now.Add(time.Minute)
	if n, _ := s.SendDue(ctx); n != 0 || len(api.calls) != 0 {
		t.Fatal("an undone message must never be sent")
	}
	if s.Cancel(ctx, id) != ErrNotFound {
		t.Fatal("cancel only once")
	}
	// A normal send: delivered once with the thread, then purged of its body.
	id2, _ := s.Enqueue(ctx, "acc1", raw, "thr", "Hi", s.Now(), false)
	if n, err := s.SendDue(ctx); n != 1 || err != nil {
		t.Fatalf("send: %d %v", n, err)
	}
	if len(api.calls) != 1 || api.calls[0].path != "/users/me/messages/send" || api.calls[0].account != "acc1" {
		t.Fatalf("calls: %+v", api.calls)
	}
	var sent map[string]string
	_ = json.Unmarshal([]byte(api.calls[0].body), &sent)
	if sent["raw"] != raw || sent["threadId"] != "thr" {
		t.Fatalf("body: %v", sent)
	}
	if n, _ := s.SendDue(ctx); n != 0 || len(api.calls) != 1 {
		t.Fatal("sent exactly once")
	}
	var left []byte
	_ = s.DB.QueryRow(`SELECT enc_raw FROM mail_outbox WHERE id=?`, id2).Scan(&left)
	if len(left) != 0 {
		t.Fatal("body must be dropped after sending")
	}
	if _, err := s.Enqueue(ctx, "acc1", "!!notbase64!!", "", "x", s.Now(), false); err != ErrInvalid {
		t.Fatalf("invalid raw: %v", err)
	}
	if _, err := s.Enqueue(ctx, "acc1", raw, "", "x", s.Now().AddDate(2, 0, 0), true); err != ErrInvalid {
		t.Fatalf("too far: %v", err)
	}
}

func TestScheduledSendLateAndRetries(t *testing.T) {
	ctx := context.Background()
	s, api, n, now := setup(t)
	if _, err := s.Enqueue(ctx, "acc1", raw, "", "Quarterly report", s.Now().Add(time.Hour), true); err != nil {
		t.Fatal(err)
	}
	*now = now.Add(3 * time.Hour) // the gateway was down at the scheduled time
	if sent, _ := s.SendDue(ctx); sent != 1 {
		t.Fatal("overdue scheduled mail is sent as soon as the gateway is back")
	}
	if len(n.got) != 1 || !strings.HasPrefix(n.got[0], "mail.late|warning|Scheduled email sent late") {
		t.Fatalf("late notice: %v", n.got)
	}
	// Failure handling: retries twice, then fails with a notification.
	api.respond = func(call) (*gapi.Response, error) { return &gapi.Response{Status: 500}, nil }
	id, _ := s.Enqueue(ctx, "acc1", raw, "", "Flaky", s.Now(), false)
	for i := 0; i < 3; i++ {
		_, _ = s.SendDue(ctx)
		*now = now.Add(time.Minute)
	}
	items, _ := s.Outbox(ctx)
	var st string
	for _, it := range items {
		if it.ID == id {
			st = it.Status
		}
	}
	if st != "failed" || len(n.got) != 2 || !strings.HasPrefix(n.got[1], "mail.failed|danger") {
		t.Fatalf("status %q notes %v", st, n.got)
	}
	// A revoked grant does not retry.
	api.respond = func(call) (*gapi.Response, error) { return nil, gapi.ErrReconnect }
	id2, _ := s.Enqueue(ctx, "acc1", raw, "", "Revoked", s.Now(), false)
	_, _ = s.SendDue(ctx)
	items, _ = s.Outbox(ctx)
	for _, it := range items {
		if it.ID == id2 && (it.Status != "failed" || it.Error != "reconnect") {
			t.Fatalf("%+v", it)
		}
	}
}

func TestSnoozeReturnsThreadToInbox(t *testing.T) {
	ctx := context.Background()
	s, api, n, now := setup(t)
	if _, err := s.Snooze(ctx, "acc1", "thr", "Label_1", s.Now().Add(-time.Minute)); err != ErrInvalid {
		t.Fatal("past times are invalid")
	}
	id, err := s.Snooze(ctx, "acc1", "thr", "Label_1", s.Now().Add(time.Hour))
	if err != nil {
		t.Fatal(err)
	}
	if got, _ := s.Snoozed(ctx); len(got) != 1 || got[0].Thread != "thr" {
		t.Fatalf("%v", got)
	}
	if k, _ := s.ReturnDue(ctx); k != 0 {
		t.Fatal("not yet")
	}
	*now = now.Add(2 * time.Hour)
	if k, _ := s.ReturnDue(ctx); k != 1 {
		t.Fatal("due")
	}
	c := api.calls[len(api.calls)-1]
	if c.path != "/users/me/threads/thr/modify" || !strings.Contains(c.body, `"INBOX"`) || !strings.Contains(c.body, `"removeLabelIds":["Label_1"]`) {
		t.Fatalf("%+v", c)
	}
	if len(n.got) != 1 || !strings.HasPrefix(n.got[0], "mail.snooze") {
		t.Fatalf("%v", n.got)
	}
	if k, _ := s.ReturnDue(ctx); k != 0 {
		t.Fatal("once")
	}
	id2, _ := s.Snooze(ctx, "acc1", "thr2", "Label_1", s.Now().Add(time.Hour))
	if err := s.Unsnooze(ctx, id2); err != nil || s.Unsnooze(ctx, id2) != ErrNotFound {
		t.Fatal("unsnooze once")
	}
	_ = id
}

func TestSettingsAndNewMailWatcher(t *testing.T) {
	ctx := context.Background()
	s, api, n, _ := setup(t)
	if d := s.GetSettings(ctx); d.UndoSeconds != 10 {
		t.Fatalf("%+v", d)
	}
	if s.PutSettings(ctx, Settings{UndoSeconds: 3}) != ErrInvalid || s.PutSettings(ctx, Settings{UndoSeconds: 31}) != ErrInvalid {
		t.Fatal("5–30 s only")
	}
	if err := s.PutSettings(ctx, Settings{UndoSeconds: 20, Accounts: map[string]AccountSettings{"acc1": {Push: true, PrimaryOnly: true}}}); err != nil {
		t.Fatal(err)
	}
	if s.GetSettings(ctx).UndoSeconds != 20 {
		t.Fatal("stored")
	}
	api.respond = func(c call) (*gapi.Response, error) {
		switch {
		case c.path == "/users/me/profile":
			return &gapi.Response{Status: 200, Body: []byte(`{"historyId":"100"}`)}, nil
		case c.path == "/users/me/history":
			return &gapi.Response{Status: 200, Body: []byte(`{"historyId":"105","history":[{"messagesAdded":[{"message":{"id":"m1","labelIds":["INBOX","UNREAD"]}},{"message":{"id":"m2","labelIds":["INBOX","CATEGORY_PROMOTIONS"]}},{"message":{"id":"m3","labelIds":["SENT"]}}]}]}`)}, nil
		case strings.HasPrefix(c.path, "/users/me/messages/"):
			return &gapi.Response{Status: 200, Body: []byte(`{"payload":{"headers":[{"name":"From","value":"Dewi <d@x.com>"},{"name":"Subject","value":"Kickoff\r\nBcc: x"}]}}`)}, nil
		}
		return &gapi.Response{Status: 200, Body: []byte(`{}`)}, nil
	}
	if k, _ := s.WatchTick(ctx); k != 0 || len(n.got) != 0 {
		t.Fatal("the first tick only records a baseline, no notification storm")
	}
	if k, _ := s.WatchTick(ctx); k != 1 {
		t.Fatalf("one Primary inbox message, not the promo or the sent copy: %d %v", k, n.got)
	}
	if n.got[0] != "mail.new|info|Dewi <d@x.com>|Kickoff  Bcc: x" {
		t.Fatalf("notification: %q", n.got[0])
	}
	for _, c := range api.calls {
		if c.account == "acc2" || c.account == "g" {
			t.Fatalf("only linked, healthy Mail accounts are watched: %+v", c)
		}
	}
	// Push can be switched off per account, and history expiry resets quietly.
	_ = s.PutSettings(ctx, Settings{UndoSeconds: 10, Accounts: map[string]AccountSettings{"acc1": {Push: false}}})
	before := len(n.got)
	_, _ = s.WatchTick(ctx)
	if len(n.got) != before {
		t.Fatal("push off")
	}
	api.respond = func(c call) (*gapi.Response, error) {
		if c.path == "/users/me/history" {
			return &gapi.Response{Status: 404}, nil
		}
		return &gapi.Response{Status: 200, Body: []byte(`{"historyId":"900"}`)}, nil
	}
	_, _ = s.WatchTick(ctx)
	var h string
	_ = s.DB.QueryRow(`SELECT history_id FROM mail_watch WHERE account='acc1'`).Scan(&h)
	if h != "900" {
		t.Fatalf("history reset: %s", h)
	}
	_ = crypto.Envelope{}
}
