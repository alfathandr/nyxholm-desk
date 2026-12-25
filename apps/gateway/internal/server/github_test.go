package server

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"net/http"
	"strings"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/ghx/ghfake"
)

func TestGitHubThroughTheGateway(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	fake := ghfake.New()
	t.Cleanup(fake.Close)
	h.feat.GH.Base, h.feat.GH.InsecureLogURLs = fake.URL, true
	hdr := bearer(access)
	if r := h.do("GET", "/v1/github/tokens", nil, nil); r.status != 401 {
		t.Fatalf("session required: %d", r.status)
	}
	if r := h.do("POST", "/v1/github/tokens", map[string]any{"label": "P", "token": ghfake.Token}, hdr); r.status != 403 {
		t.Fatalf("add needs step-up: %d", r.status)
	}
	su := bearer(access)
	su["X-StepUp"] = h.stepUp(va, access)
	add := h.do("POST", "/v1/github/tokens", map[string]any{"label": "Personal", "token": ghfake.Token}, su)
	if add.status != 200 || strings.Contains(string(add.body), ghfake.Token) {
		t.Fatalf("add: %d %s", add.status, add.body)
	}
	id := add.json(t)["id"].(string)
	api := "/v1/github/" + id + "/api"
	if r := h.do("GET", api+"/user/repos", nil, hdr); r.status != 200 || !strings.Contains(string(r.body), "alfathandr/site") {
		t.Fatalf("repos: %d", r.status)
	}
	if r := h.do("DELETE", api+"/repos/alfathandr/site", nil, hdr); r.status != 403 {
		t.Fatalf("delete repo must be refused: %d", r.status)
	}
	if r := h.do("POST", api+"/repos/alfathandr/site/actions/workflows/7/dispatches", map[string]any{"ref": "main", "inputs": map[string]string{"env": "prod"}}, hdr); r.status != 204 {
		t.Fatalf("dispatch: %d", r.status)
	}
	if _, d, _ := fake.Snapshot(); len(d) != 1 || !strings.Contains(d[0], "prod") {
		t.Fatalf("dispatched: %v", d)
	}
	if r := h.do("GET", "/v1/github/webhook", nil, hdr); r.status != 403 {
		t.Fatalf("secret needs step-up: %d", r.status)
	}
	su["X-StepUp"] = h.stepUp(va, access)
	sec := h.do("GET", "/v1/github/webhook", nil, su).json(t)["secret"].(string)
	body := []byte(`{"action":"completed","workflow_run":{"id":9,"name":"Deploy","conclusion":"failure","head_branch":"main"},"repository":{"full_name":"alfathandr/site","default_branch":"main"}}`)
	post := func(sig string) int {
		r, _ := http.NewRequest("POST", h.srv.URL+"/hooks/github", bytes.NewReader(body))
		r.Header.Set("X-Hub-Signature-256", sig)
		r.Header.Set("X-GitHub-Event", "workflow_run")
		resp, err := http.DefaultClient.Do(r)
		if err != nil {
			t.Fatal(err)
		}
		_ = resp.Body.Close()
		return resp.StatusCode
	}
	if post("sha256=00") != 401 {
		t.Fatal("forged hook accepted")
	}
	m := hmac.New(sha256.New, []byte(sec))
	m.Write(body)
	if post("sha256="+hex.EncodeToString(m.Sum(nil))) != 204 {
		t.Fatal("signed hook rejected")
	}
	var n int
	_ = h.feat.St.DB.QueryRow(`SELECT COUNT(*) FROM notifications WHERE kind='github.workflow'`).Scan(&n)
	if n != 1 {
		t.Fatalf("alert not raised: %d", n)
	}
}
