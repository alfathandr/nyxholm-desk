package server

import (
	"context"
	"encoding/base64"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"
)

func TestMailEndpointsOutboxSnoozeSettingsAndImageProxy(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)
	for _, p := range []string{"/v1/mail/outbox", "/v1/mail/snooze", "/v1/mail/settings"} {
		if r := h.do("GET", p, nil, nil); r.status != 401 {
			t.Fatalf("%s needs a session: %d", p, r.status)
		}
	}
	// Settings: defaults and validation (undo window 5–30 s).
	if s := h.do("GET", "/v1/mail/settings", nil, hdr).json(t); s["undoSeconds"].(float64) != 10 {
		t.Fatalf("defaults: %v", s)
	}
	if r := h.do("PUT", "/v1/mail/settings", map[string]any{"undoSeconds": 2}, hdr); r.status != 400 {
		t.Fatalf("undo window: %d", r.status)
	}
	if r := h.do("PUT", "/v1/mail/settings", map[string]any{"undoSeconds": 15, "accounts": map[string]any{"a": map[string]bool{"push": false}}}, hdr); r.status != 200 {
		t.Fatalf("put settings: %d", r.status)
	}

	// Outbox: queued inside the undo window, visible, withdrawn before it elapses.
	raw := base64.RawURLEncoding.EncodeToString([]byte("From: a@b.c\r\nTo: d@e.f\r\nSubject: Hi\r\n\r\nBody"))
	q := h.do("POST", "/v1/mail/outbox", map[string]any{"account": "acc", "raw": raw, "subject": "Hi"}, hdr)
	if q.status != 200 {
		t.Fatalf("queue: %d %s", q.status, q.body)
	}
	body := q.json(t)
	id := body["id"].(string)
	if at := int64(body["sendAt"].(float64)); at < time.Now().Unix()+13 || at > time.Now().Unix()+17 {
		t.Fatalf("send time must follow the 15 s undo setting: %d", at-time.Now().Unix())
	}
	if items := h.do("GET", "/v1/mail/outbox", nil, hdr).json(t)["items"].([]any); len(items) != 1 {
		t.Fatalf("outbox: %v", items)
	}
	if r := h.do("DELETE", "/v1/mail/outbox/"+id, nil, hdr); r.status != 204 {
		t.Fatalf("undo: %d", r.status)
	}
	if r := h.do("DELETE", "/v1/mail/outbox/"+id, nil, hdr); r.status != 404 {
		t.Fatalf("undo twice: %d", r.status)
	}
	if r := h.do("POST", "/v1/mail/outbox", map[string]any{"account": "acc", "raw": "!!bad!!"}, hdr); r.status != 400 {
		t.Fatalf("bad raw: %d", r.status)
	}
	sch := h.do("POST", "/v1/mail/outbox", map[string]any{"account": "acc", "raw": raw, "subject": "Later", "scheduled": true, "sendAt": time.Now().Add(2 * time.Hour).Unix()}, hdr).json(t)
	if at := int64(sch["sendAt"].(float64)); at < time.Now().Unix()+7000 {
		t.Fatalf("scheduled send time kept: %d", at)
	}

	// Snooze.
	sn := h.do("POST", "/v1/mail/snooze", map[string]any{"account": "acc", "threadId": "t1", "labelId": "Label_1", "until": time.Now().Add(time.Hour).Unix()}, hdr)
	if sn.status != 200 {
		t.Fatalf("snooze: %d %s", sn.status, sn.body)
	}
	if r := h.do("POST", "/v1/mail/snooze", map[string]any{"account": "acc", "threadId": "t1", "labelId": "L", "until": 1}, hdr); r.status != 400 {
		t.Fatalf("past snooze: %d", r.status)
	}
	if r := h.do("DELETE", "/v1/mail/snooze/"+sn.json(t)["id"].(string), nil, hdr); r.status != 204 {
		t.Fatalf("unsnooze: %d", r.status)
	}

	// Image proxy: https raster images only, via the gateway.
	img := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/ok.png":
			w.Header().Set("Content-Type", "image/png")
			_, _ = w.Write([]byte("\x89PNG\r\n\x1a\n fake"))
		case "/evil.svg":
			w.Header().Set("Content-Type", "image/svg+xml")
			_, _ = w.Write([]byte("<svg onload=alert(1)/>"))
		case "/page.html":
			w.Header().Set("Content-Type", "text/html")
			_, _ = w.Write([]byte("<script>alert(1)</script>"))
		case "/big.png":
			w.Header().Set("Content-Type", "image/png")
			_, _ = w.Write(make([]byte, 9<<20))
		}
	}))
	t.Cleanup(img.Close)
	h.feat.Pub = img.Client()
	get := func(u string) resp {
		return h.do("GET", "/v1/mail/image?url="+url.QueryEscape(u), nil, hdr)
	}
	if r := get(img.URL + "/ok.png"); r.status != 200 || !strings.HasPrefix(string(r.body), "\x89PNG") {
		t.Fatalf("image: %d", r.status)
	}
	for path, want := range map[string]int{"/evil.svg": 415, "/page.html": 415, "/big.png": 413} {
		if r := get(img.URL + path); r.status != want {
			t.Fatalf("%s: got %d want %d", path, r.status, want)
		}
	}
	for _, bad := range []string{"http://example.com/a.png", "ftp://x/y.png", "https://user:pw@x/y.png", "javascript:alert(1)", ""} {
		if r := get(bad); r.status != 400 {
			t.Fatalf("%q must be refused: %d", bad, r.status)
		}
	}
}

func TestGmailPushHookNeedsAGoogleIDTokenFromTheRightAccount(t *testing.T) {
	h := newHarness(t, true)
	h.onboard()
	h.feat.GmailPush = &GmailPushVerifier{
		Audience: "https://api.example/hooks/gmail", Email: "push@proj.iam.gserviceaccount.com",
		Verify: func(_ context.Context, raw, aud string) (string, bool, error) {
			if aud != "https://api.example/hooks/gmail" {
				return "", false, errors.New("aud")
			}
			switch raw {
			case "good":
				return "push@proj.iam.gserviceaccount.com", true, nil
			case "stranger":
				return "evil@example.com", true, nil
			}
			return "", false, errors.New("bad token")
		},
	}
	post := func(auth string) int {
		r, _ := http.NewRequest("POST", h.srv.URL+"/hooks/gmail", strings.NewReader(`{"message":{"data":"e30="}}`))
		if auth != "" {
			r.Header.Set("Authorization", auth)
		}
		resp, err := http.DefaultClient.Do(r)
		if err != nil {
			t.Fatal(err)
		}
		_ = resp.Body.Close()
		return resp.StatusCode
	}
	for _, a := range []string{"", "Bearer ", "Bearer nope", "Bearer stranger", "good"} {
		if c := post(a); c != 401 {
			t.Fatalf("%q must be refused: %d", a, c)
		}
	}
	ch, cancel := h.feat.Hub.Subscribe()
	defer cancel()
	if c := post("Bearer good"); c != 204 {
		t.Fatalf("a delivery from the push service account: %d", c)
	}
	select {
	case e := <-ch:
		if e.Type != "mail" {
			t.Fatalf("event %s", e.Type)
		}
	case <-time.After(time.Second):
		t.Fatal("no realtime hint")
	}
}
