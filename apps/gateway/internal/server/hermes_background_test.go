package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestHermesBackgroundRunContinuesGroupHandoffAndStopsOnlySelectedSession(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)
	grant := h.do("POST", "/v1/auth/stepup/begin?allowTrusted=true", nil, hdr)
	if grant.status != http.StatusCreated {
		t.Fatalf("authorization: %d", grant.status)
	}
	hdr["X-StepUp"] = grant.json(t)["token"].(string)
	stopped := make(chan string, 2)
	release := make(chan struct{})
	handoff := make(chan struct{})
	defer close(release)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasSuffix(r.URL.Path, "/stop") {
			stopped <- r.URL.Path
			w.WriteHeader(http.StatusNoContent)
			return
		}
		if strings.HasSuffix(r.URL.Path, "/approval") {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		if !strings.HasSuffix(r.URL.Path, "/chat/completions") {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		var body struct{ Model string }
		if json.NewDecoder(r.Body).Decode(&body) != nil {
			http.Error(w, "invalid body", http.StatusBadRequest)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		session := r.Header.Get("X-Hermes-Session-Id")
		switch {
		case body.Model == "reviewer":
			_, _ = fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"Reviewed\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")
		case strings.Contains(session, ":"):
			select {
			case <-r.Context().Done():
				return
			case <-handoff:
			}
			_, _ = fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"Please check @Reviewer. <hermes-artifact identifier='brief' title='Brief' type='markdown'>Summary</hermes-artifact>\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")
		default:
			_, _ = fmt.Fprint(w, "event: approval.request\ndata: {\"run_id\":\"remote-"+session+"\",\"request_id\":\"permission\"}\n\ndata: {\"choices\":[{\"delta\":{\"content\":\"Working\"}}]}\n\n")
			_ = http.NewResponseController(w).Flush()
			select {
			case <-r.Context().Done():
			case <-release:
			}
		}
	}))
	defer upstream.CloseClientConnections()
	t.Cleanup(upstream.Close)

	profile := func(name, slug string) string {
		r := h.do("POST", "/v1/hermes/profiles", map[string]any{
			"name": name, "slug": slug, "baseUrl": upstream.URL, "apiKey": "test-key", "allowPrivate": true,
		}, hdr)
		if r.status != http.StatusOK {
			t.Fatalf("create profile: %d %s", r.status, r.body)
		}
		return r.json(t)["id"].(string)
	}
	leader, reviewer := profile("Leader", ""), profile("Reviewer", "reviewer")
	session := func(scope, title string) string {
		path := "/v1/hermes/profiles/" + scope + "/sessions"
		r := h.do("POST", path, map[string]string{"title": title}, hdr)
		if r.status != http.StatusOK {
			t.Fatalf("create session: %d %s", r.status, r.body)
		}
		return path + "/" + r.json(t)["id"].(string)
	}
	start := func(path string, group map[string]any) string {
		r := h.do("POST", path+"/run", map[string]any{
			"userMessage": map[string]string{"role": "user", "content": "Work"},
			"chat":        map[string]any{"messages": []map[string]string{{"role": "user", "content": "Work"}}},
			"group":       group,
		}, hdr)
		if r.status != http.StatusAccepted {
			t.Fatalf("start run: %d %s", r.status, r.body)
		}
		return r.json(t)["id"].(string)
	}
	wait := func(path string, status int, fragment string) {
		t.Helper()
		deadline := time.Now().Add(4 * time.Second)
		for time.Now().Before(deadline) {
			r := h.do("GET", path, nil, hdr)
			if r.status == status && strings.Contains(string(r.body), fragment) {
				return
			}
			time.Sleep(20 * time.Millisecond)
		}
		t.Fatalf("did not see HTTP %d and %q on %s", status, fragment, path)
	}

	one := session(leader, "First")
	two := session(leader, "Second")
	group := session("group_all", "Group")
	oneRun, twoRun := start(one, nil), start(two, nil)
	start(group, map[string]any{
		"targets": []string{leader}, "authors": []string{""},
		"prompts": map[string]string{leader: "Lead the discussion", reviewer: "Review"},
	})
	wait(one+"/run", http.StatusOK, "Working")
	wait(two+"/run", http.StatusOK, "Working")
	view := h.do("GET", two+"/run", nil, hdr).json(t)["turns"].([]any)[0].(map[string]any)
	answer := h.do("PATCH", two+"/run/"+twoRun, map[string]any{"turnId": view["id"], "requestId": "permission", "choice": "once"}, hdr)
	if answer.status != http.StatusNoContent {
		t.Fatalf("could not answer the running session's prompt: %d %s", answer.status, answer.body)
	}
	wait(two+"/run", http.StatusOK, `"resolved":"once"`)
	activeRes := h.do("GET", "/v1/hermes/runs/active", nil, hdr)
	if activeRes.status != http.StatusOK {
		t.Fatalf("active runs: %d %s", activeRes.status, activeRes.body)
	}
	activeItems, _ := activeRes.json(t)["items"].([]any)
	if len(activeItems) != 3 {
		t.Fatalf("expected 3 active runs (two profile + one group), got %d: %s", len(activeItems), activeRes.body)
	}
	if !strings.Contains(string(activeRes.body), `"needsInput":true`) || !strings.Contains(string(activeRes.body), `"scopeId":"group_all"`) {
		t.Fatalf("unexpected active runs payload: %s", activeRes.body)
	}
	for _, r := range []resp{
		h.do("DELETE", one, nil, hdr),
		h.do("POST", one+"/run", map[string]any{"chat": map[string]any{"messages": []map[string]string{{"role": "user", "content": "Duplicate"}}}}, hdr),
	} {
		if r.status != http.StatusConflict {
			t.Fatalf("running session should reject conflicting action: %d %s", r.status, r.body)
		}
	}
	close(handoff)
	wait(group+"/run", http.StatusNoContent, "")
	wait(group+"/messages", http.StatusOK, "Reviewed")
	wait(group+"/artifacts", http.StatusOK, "Summary")

	if r := h.do("DELETE", one+"/run/"+twoRun, nil, hdr); r.status != http.StatusNotFound {
		t.Fatalf("another session's run was accepted: %d", r.status)
	}
	if r := h.do("DELETE", one+"/run/"+oneRun, nil, hdr); r.status != http.StatusNoContent {
		t.Fatalf("stop: %d %s", r.status, r.body)
	}
	select {
	case path := <-stopped:
		_, sessionID, _ := strings.Cut(one, "/sessions/")
		if path != "/v1/runs/remote-"+sessionID+"/stop" {
			t.Fatalf("wrong upstream run stopped: %s", path)
		}
	case <-time.After(4 * time.Second):
		t.Fatal("upstream Stop was not sent")
	}
	wait(one+"/run", http.StatusNoContent, "")
	wait(one+"/messages", http.StatusOK, "cancelled")
	wait(two+"/run", http.StatusOK, "Working")
	if r := h.do("DELETE", two+"/run/"+twoRun, nil, hdr); r.status != http.StatusNoContent {
		t.Fatalf("stop second: %d", r.status)
	}
	wait(two+"/run", http.StatusNoContent, "")
	emptyRes := h.do("GET", "/v1/hermes/runs/active", nil, hdr)
	if emptyRes.status != http.StatusOK || len(emptyRes.json(t)["items"].([]any)) != 0 {
		t.Fatalf("expected 0 active runs after completion, got %d %s", emptyRes.status, emptyRes.body)
	}
}
