package planner

import (
	"context"
	"encoding/json"
	"fmt"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/gapi"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

type fakeAPI struct{ body string }

func (f *fakeAPI) Do(context.Context, gapi.Request) (*gapi.Response, error) {
	return &gapi.Response{Status: 200, Body: []byte(f.body)}, nil
}

type rec struct{ got []string }

func (r *rec) Notify(_ context.Context, kind, sev, title, body, _ string) {
	r.got = append(r.got, kind+"|"+sev+"|"+title+"|"+body)
}

func ev(id, summary string, start time.Time, reminders string) string {
	return fmt.Sprintf(`{"id":%q,"summary":%q,"location":"Room 1","start":{"dateTime":%q},"reminders":%s}`, id, summary, start.Format(time.RFC3339), reminders)
}

func TestRemindersFireOnceAtTheRightTime(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(ctx, t.TempDir()+"/p.db")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = st.Close() }()
	now := time.Date(2026, 3, 11, 5, 0, 0, 0, time.UTC) // 12:00 WIB
	api := &fakeAPI{}
	n := &rec{}
	r := New(st.DB, api, n)
	r.Now = func() time.Time { return now }

	pop := `{"useDefault":false,"overrides":[{"method":"popup","minutes":10}]}`
	api.body = `{"items":[` + ev("soon", "Standup", now.Add(8*time.Minute), pop) + `,` + // reminder time (T-10) already passed by 2 minutes: fire
		ev("later", "Review", now.Add(40*time.Minute), pop) + `,` + // T-10 is in 30 minutes: not yet
		ev("default", "Call", now.Add(9*time.Minute), `{"useDefault":true}`) + `,` + // default 10 minutes
		ev("old", "Gone", now.Add(-20*time.Minute), pop) + `,` + // already started long ago: never
		`{"id":"allday","summary":"Holiday","start":{"date":"2026-03-11"},"reminders":{"useDefault":true}},` +
		`{"id":"x","status":"cancelled","summary":"Nope","start":{"dateTime":"` + now.Add(5*time.Minute).Format(time.RFC3339) + `"},"reminders":{"useDefault":true}}]}`
	sent, err := r.Tick(ctx)
	if err != nil || sent != 2 {
		t.Fatalf("first tick: %d %v %v", sent, err, n.got)
	}
	if n.got[0] != "planner.reminder|info|Standup|12:08 WIB · Room 1" && n.got[1] != "planner.reminder|info|Standup|12:08 WIB · Room 1" {
		t.Fatalf("notification text: %v", n.got)
	}
	if sent, _ := r.Tick(ctx); sent != 0 {
		t.Fatalf("a reminder must fire once, got %d more", sent)
	}
	now = now.Add(31 * time.Minute) // "later" (12:40) reminder at 12:30 is now due
	api.body = `{"items":[` + ev("later", "Review", time.Date(2026, 3, 11, 5, 40, 0, 0, time.UTC), pop) + `]}`
	if sent, _ := r.Tick(ctx); sent != 1 {
		t.Fatalf("later reminder: %d %v", sent, n.got)
	}
	// Bad data from Google is an error, not a crash.
	api.body = `not json`
	if _, err := r.Tick(ctx); err == nil {
		t.Fatal("bad json must error")
	}
	_ = json.Valid
}
