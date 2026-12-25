package server

import (
	"net/http"
	"testing"
	"time"
)

func TestCalendarPushChannelAndHook(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	h.fake.PerAccount = true
	h.feat.GAPI.Bases = map[string]string{"calendar": h.fake.URL + "/calendar/v3", "tasks": h.fake.URL + "/tasks/v1", "drive": h.fake.URL + "/gdrive/drive/v3", "upload": h.fake.URL + "/gdrive/upload/drive/v3", "gmail": h.fake.URL + "/gmail/v1", "people": h.fake.URL + "/people/v1"}
	hdr := bearer(access)
	if r := h.do("POST", "/v1/planner/watch", nil, nil); r.status != 401 {
		t.Fatalf("session required: %d", r.status)
	}
	if r := h.do("POST", "/v1/planner/watch", nil, hdr); r.status != 502 {
		t.Fatalf("planner not connected yet: %d", r.status)
	}
	h.linkGoogle(access, "")
	h.connect(access, h.stepUp(va, access), "planner", "", "alfathandr@gmail.com")
	if r := h.do("POST", "/v1/planner/watch", nil, hdr); r.status != 204 {
		t.Fatalf("register channel: %d %s", r.status, r.body)
	}
	id, addr, token, ok := h.fake.LastWatch()
	if !ok || id == "" || token == "" || addr == "" || addr[len(addr)-len("/hooks/calendar"):] != "/hooks/calendar" {
		t.Fatalf("channel at Google: %q %q %q %v", id, addr, token, ok)
	}
	// Registering again keeps the same channel (it is not near expiry).
	_ = h.do("POST", "/v1/planner/watch", nil, hdr)
	if id2, _, _, _ := h.fake.LastWatch(); id2 != id {
		t.Fatal("a healthy channel must not be replaced")
	}
	ch, cancel := h.feat.Hub.Subscribe()
	defer cancel()
	post := func(chID, tok, state string) int {
		r, _ := http.NewRequest("POST", h.srv.URL+"/hooks/calendar", nil)
		r.Header.Set("X-Goog-Channel-ID", chID)
		r.Header.Set("X-Goog-Channel-Token", tok)
		r.Header.Set("X-Goog-Resource-State", state)
		resp, err := http.DefaultClient.Do(r)
		if err != nil {
			t.Fatal(err)
		}
		_ = resp.Body.Close()
		return resp.StatusCode
	}
	if post(id, "wrong", "exists") != 401 || post("other", token, "exists") != 401 {
		t.Fatal("a notification without the right channel and token must be refused")
	}
	if post(id, token, "sync") != 204 {
		t.Fatal("sync ping accepted")
	}
	select {
	case e := <-ch:
		t.Fatalf("the sync ping must not reach the browser: %v", e.Type)
	case <-time.After(150 * time.Millisecond):
	}
	if post(id, token, "exists") != 204 {
		t.Fatal("change notification accepted")
	}
	select {
	case e := <-ch:
		if e.Type != "cal" {
			t.Fatalf("event %s", e.Type)
		}
	case <-time.After(time.Second):
		t.Fatal("change not pushed")
	}
}
