package server

import (
	"encoding/base64"
	"net/http"
	"net/url"
	"strings"
	"testing"
	"time"
)

// connect runs an OAuth dance for role (planner|mail) as the account `email` the fake will report.
func (h *harness) connect(access, stepUp, role, project, email string) {
	h.t.Helper()
	hdr := bearer(access)
	hdr["X-StepUp"] = stepUp
	h.fake.IDEmail = email
	body := map[string]string{"role": role}
	if project != "" {
		body["project"] = project
	}
	start := h.do("POST", "/v1/integrations/google/start", body, hdr)
	if start.status != 200 {
		h.t.Fatalf("start %s: %d %s", role, start.status, start.body)
	}
	u, _ := url.Parse(start.json(h.t)["url"].(string))
	// Visit the consent screen so the fake records the scopes that were asked for (it grants exactly those).
	nf := &http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	if resp, err := nf.Get(u.String()); err == nil {
		_ = resp.Body.Close()
	}
	res, _ := h.raw("GET", "/v1/integrations/google/callback?code=good&state="+url.QueryEscape(u.Query().Get("state")), nil, nil)
	if res.StatusCode != 302 {
		h.t.Fatalf("callback: %d", res.StatusCode)
	}
	if loc := res.Header.Get("Location"); strings.Contains(loc, "link_error") {
		h.t.Fatalf("link failed: %s", loc)
	}
}

func TestGoogleAPIProxyPlannerAndMail(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	h.fake.PerAccount = true
	h.feat.GAPI.Bases = map[string]string{"calendar": h.fake.URL + "/calendar/v3", "tasks": h.fake.URL + "/tasks/v1", "drive": h.fake.URL + "/gdrive/drive/v3", "upload": h.fake.URL + "/gdrive/upload/drive/v3", "gmail": h.fake.URL + "/gmail/v1", "people": h.fake.URL + "/people/v1"}
	hdr := bearer(access)

	if r := h.do("GET", "/v1/google/primary/calendar/users/me/calendarList", nil, nil); r.status != 401 {
		t.Fatalf("session required: %d", r.status)
	}
	// Without the Planner grant the planner account does not even exist for Calendar.
	if r := h.do("GET", "/v1/google/primary/calendar/users/me/calendarList", nil, hdr); r.status != 404 {
		t.Fatalf("not linked: %d", r.status)
	}
	h.linkGoogle(access, "")
	// Planner needs step-up and extends the parent grant.
	if r := h.do("POST", "/v1/integrations/google/start", map[string]string{"role": "planner"}, hdr); r.status != 403 && r.status != 400 {
		t.Fatalf("planner consent needs step-up: %d", r.status)
	}
	h.connect(access, h.stepUp(va, access), "planner", "", "alfathandr@gmail.com")

	cal := h.do("GET", "/v1/google/primary/calendar/users/me/calendarList", nil, hdr)
	if cal.status != 200 || !strings.Contains(string(cal.body), "Asia/Jakarta") {
		t.Fatalf("calendar list: %d %s", cal.status, cal.body)
	}
	// Create and read back an event; a refused path never reaches Google.
	start := time.Now().Add(time.Hour).UTC().Format(time.RFC3339)
	end := time.Now().Add(2 * time.Hour).UTC().Format(time.RFC3339)
	ev := h.do("POST", "/v1/google/primary/calendar/calendars/primary/events?conferenceDataVersion=1", map[string]any{"summary": "Standup", "start": map[string]string{"dateTime": start}, "end": map[string]string{"dateTime": end}, "conferenceData": map[string]any{"createRequest": map[string]string{"requestId": "x"}}}, hdr)
	if ev.status != 200 || !strings.Contains(string(ev.body), "meet.example") {
		t.Fatalf("event: %d %s", ev.status, ev.body)
	}
	list := h.do("GET", "/v1/google/primary/calendar/calendars/primary/events?singleEvents=true&timeMin="+url.QueryEscape(time.Now().UTC().Format(time.RFC3339)), nil, hdr)
	if !strings.Contains(string(list.body), "Standup") || !strings.Contains(string(list.body), "nextSyncToken") {
		t.Fatalf("list: %s", list.body)
	}
	for _, bad := range []string{"/v1/google/primary/calendar/calendars", "/v1/google/primary/gmail/users/me/profile", "/v1/google/primary/drive/about", "/v1/google/primary/nope/x"} {
		if r := h.do("GET", bad, nil, hdr); r.status != 403 && r.status != 404 {
			t.Fatalf("%s must be refused or unknown: %d", bad, r.status)
		}
	}
	// Tasks.
	tl := h.do("POST", "/v1/google/primary/tasks/lists/@default/tasks", map[string]any{"title": "Write proposal", "due": "2026-03-12T00:00:00.000Z"}, hdr)
	if tl.status != 200 {
		t.Fatalf("task: %d %s", tl.status, tl.body)
	}
	// Notes via drive.file: folder + file + revision.
	folder := h.do("POST", "/v1/google/primary/drive/files", map[string]any{"name": "Nyxholm", "mimeType": "application/vnd.google-apps.folder"}, hdr).json(t)["id"].(string)
	if folder == "" {
		t.Fatal("folder")
	}

	// Mail accounts: two different Google accounts, one per project; isolated mailboxes.
	h.connect(access, h.stepUp(va, access), "mail", "b", "mail.b@gmail.com")
	h.connect(access, h.stepUp(va, access), "mail", "a", "work@studio.example")
	ints := h.do("GET", "/v1/integrations", nil, hdr).json(t)["items"].([]any)
	ids := map[string]string{}
	for _, it := range ints {
		m := it.(map[string]any)
		if m["provider"] == "gmail" {
			ids[m["account"].(string)] = m["id"].(string)
		}
	}
	if len(ids) != 2 {
		t.Fatalf("two mail accounts expected: %v", ints)
	}
	gm := func(acc, path string) string { return "/v1/google/" + ids[acc] + "/gmail/users/me" + path }
	threads := h.do("GET", gm("mail.b@gmail.com", "/threads?labelIds=INBOX&maxResults=10"), nil, hdr)
	if threads.status != 200 || !strings.Contains(string(threads.body), "t-kickoff") {
		t.Fatalf("threads: %d %s", threads.status, threads.body)
	}
	if r := h.do("GET", "/v1/google/"+ids["mail.b@gmail.com"]+"/calendar/users/me/calendarList", nil, hdr); r.status != 404 {
		t.Fatalf("a mail account must not reach Calendar: %d", r.status)
	}
	// Search syntax and modify.
	q := h.do("GET", gm("work@studio.example", "/threads?q="+url.QueryEscape("from:dewi is:unread")), nil, hdr)
	if !strings.Contains(string(q.body), "t-kickoff") || strings.Contains(string(q.body), "t-promo") {
		t.Fatalf("search: %s", q.body)
	}
	if r := h.do("POST", gm("work@studio.example", "/threads/t-kickoff/modify"), map[string]any{"removeLabelIds": []string{"UNREAD"}}, hdr); r.status != 200 {
		t.Fatalf("modify: %d", r.status)
	}
	unread := h.do("GET", gm("work@studio.example", "/threads?q=is:unread"), nil, hdr)
	if strings.Contains(string(unread.body), "t-kickoff") {
		t.Fatalf("mark read must stick: %s", unread.body)
	}
	// The other account's mailbox is untouched.
	if still := h.do("GET", gm("mail.b@gmail.com", "/threads?q=is:unread"), nil, hdr); !strings.Contains(string(still.body), "t-kickoff") {
		t.Fatalf("mailboxes must be isolated: %s", still.body)
	}
	// Send between the two accounts: delivered to the other inbox.
	raw := "From: mail.b@gmail.com\r\nTo: work@studio.example\r\nSubject: Hello there\r\n\r\nBody"
	send := h.do("POST", gm("mail.b@gmail.com", "/messages/send"), map[string]any{"raw": base64.URLEncoding.EncodeToString([]byte(raw))}, hdr)
	if send.status != 200 {
		t.Fatalf("send: %d %s", send.status, send.body)
	}
	if got := h.do("GET", gm("work@studio.example", "/threads?q="+url.QueryEscape("subject:hello")), nil, hdr); !strings.Contains(string(got.body), "threads") || strings.Contains(string(got.body), `"threads":null`) {
		t.Fatalf("delivery: %s", got.body)
	}
	// Permanent delete needs step-up.
	if r := h.do("DELETE", gm("mail.b@gmail.com", "/threads/t-promo"), nil, hdr); r.status != 403 && r.status != 400 {
		t.Fatalf("permanent delete needs step-up: %d", r.status)
	}
	hdr["X-StepUp"] = h.stepUp(va, access)
	if r := h.do("DELETE", gm("mail.b@gmail.com", "/threads/t-promo"), nil, hdr); r.status != 204 {
		t.Fatalf("delete: %d", r.status)
	}
	if !strings.Contains(string(h.do("GET", "/v1/audit?limit=100", nil, bearer(access)).body), "google.change") {
		t.Fatal("changes must be audited")
	}
}

func TestGoogleNotesViaDriveFile(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	h.fake.PerAccount = true
	h.feat.GAPI.Bases = map[string]string{"drive": h.fake.URL + "/gdrive/drive/v3", "upload": h.fake.URL + "/gdrive/upload/drive/v3"}
	hdr := bearer(access)
	h.linkGoogle(access, "")
	h.connect(access, h.stepUp(va, access), "planner", "", "alfathandr@gmail.com")
	folder := h.do("POST", "/v1/google/primary/drive/files", map[string]any{"name": "Notes", "mimeType": "application/vnd.google-apps.folder"}, hdr).json(t)["id"].(string)
	b := "bnd"
	body := "--" + b + "\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n" + `{"name":"A.md","parents":["` + folder + `"],"mimeType":"text/markdown","appProperties":{"tags":"x"}}` + "\r\n--" + b + "\r\nContent-Type: text/markdown\r\n\r\n# hello world\r\n--" + b + "--"
	req, _ := http.NewRequest("POST", h.srv.URL+"/v1/google/primary/upload/files?uploadType=multipart", strings.NewReader(body))
	req.Header.Set("Content-Type", "multipart/related; boundary="+b)
	req.Header.Set("Origin", appOr)
	req.Header.Set("Authorization", "Bearer "+access)
	resp, err := http.DefaultClient.Do(req)
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("upload: %v %v", err, resp)
	}
	q := url.QueryEscape("'" + folder + "' in parents and trashed = false and mimeType = 'text/markdown'")
	list := h.do("GET", "/v1/google/primary/drive/files?q="+q, nil, hdr)
	if !strings.Contains(string(list.body), "A.md") {
		t.Fatalf("list: %s", list.body)
	}
}
