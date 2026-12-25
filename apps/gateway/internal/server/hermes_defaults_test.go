package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"
)

func TestHermesSharedDefaultsAndSkillCompatibility(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)
	grant := h.do("POST", "/v1/auth/stepup/begin?allowTrusted=true", nil, hdr)
	if grant.status != http.StatusCreated {
		t.Fatalf("authorization: %d", grant.status)
	}
	hdr["X-StepUp"] = grant.json(t)["token"].(string)

	type selection struct {
		Model    string
		Provider string
		Options  map[string]any `json:"model_options"`
	}
	requests := make(chan selection, 8)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/api/skills" && r.URL.Query().Get("profile") == "reviewer" {
			w.Header().Set("Content-Type", "application/json")
			_, _ = fmt.Fprint(w, `[{"name":"reviewer-skill"}]`)
			return
		}
		if !strings.HasSuffix(r.URL.Path, "/v1/chat/completions") {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		var got selection
		if json.NewDecoder(r.Body).Decode(&got) != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		requests <- got
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"Reply\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")
	}))
	t.Cleanup(upstream.Close)
	create := func(name, slug string) string {
		r := h.do("POST", "/v1/hermes/profiles", map[string]any{
			"name": name, "slug": slug, "baseUrl": upstream.URL, "apiKey": "test-key", "allowPrivate": true,
			"defaultModel": name + "-model", "defaultProvider": name + "-provider",
			"reasoningEffort": "high", "serviceTier": "normal",
		}, hdr)
		if r.status != http.StatusOK {
			t.Fatalf("create profile: %d %s", r.status, r.body)
		}
		return r.json(t)["id"].(string)
	}
	leader, reviewer := create("Leader", ""), create("Reviewer", "reviewer")
	delete(hdr, "X-StepUp")
	if r := h.do("GET", "/v1/hermes/profiles/"+reviewer+"/skills", nil, hdr); r.status != http.StatusOK || !strings.Contains(string(r.body), "reviewer-skill") {
		t.Fatalf("profile-scoped legacy skills: %d %s", r.status, r.body)
	}
	if r := h.do("GET", "/v1/hermes/profiles/"+leader+"/skills", nil, hdr); r.status != http.StatusNotFound {
		t.Fatalf("unavailable skill listing should not look empty: %d %s", r.status, r.body)
	}

	const settings = "/v1/hermes/settings/defaults"
	set := func(defaults map[string]string, want int) {
		t.Helper()
		r := h.do("PATCH", settings, defaults, hdr)
		if r.status != want {
			t.Fatalf("save defaults: %d %s", r.status, r.body)
		}
	}
	set(map[string]string{"reasoningEffort": "unknown"}, http.StatusBadRequest)
	set(map[string]string{"provider": "shared-provider", "model": " shared-model ", "reasoningEffort": "low", "serviceTier": "fast"}, http.StatusOK)
	if r := h.do("GET", settings, nil, hdr); r.status != http.StatusOK || r.json(t)["model"] != "shared-model" {
		t.Fatalf("read persisted defaults: %d %s", r.status, r.body)
	}

	start := func(scope string, override map[string]any, group map[string]any) {
		t.Helper()
		path := "/v1/hermes/profiles/" + scope + "/sessions"
		r := h.do("POST", path, map[string]string{"title": "Defaults test"}, hdr)
		if r.status != http.StatusOK {
			t.Fatalf("create session: %d %s", r.status, r.body)
		}
		chat := map[string]any{"messages": []map[string]string{{"role": "user", "content": "Work"}}}
		for key, value := range override {
			chat[key] = value
		}
		r = h.do("POST", path+"/"+r.json(t)["id"].(string)+"/run", map[string]any{"chat": chat, "group": group}, hdr)
		if r.status != http.StatusAccepted {
			t.Fatalf("start run: %d %s", r.status, r.body)
		}
	}
	expectRequest := func(want selection) {
		t.Helper()
		select {
		case got := <-requests:
			if !reflect.DeepEqual(got, want) {
				t.Fatalf("upstream model settings = %+v, want %+v", got, want)
			}
		case <-time.After(4 * time.Second):
			t.Fatal("no request reached Hermes")
		}
	}
	start("group_all", nil, map[string]any{"targets": []string{leader, reviewer}, "authors": []string{""}})
	shared := selection{"shared-model", "shared-provider", map[string]any{"reasoning_effort": "low", "service_tier": "fast"}}
	expectRequest(shared)
	expectRequest(shared)
	off := map[string]any{"enabled": false}
	start(leader, map[string]any{"model": "manual-model", "modelOptions": map[string]any{"reasoning": off}}, nil)
	expectRequest(selection{"manual-model", "", map[string]any{"reasoning": off, "service_tier": "fast"}})
	set(map[string]string{}, http.StatusOK)
	start(reviewer, nil, nil)
	expectRequest(selection{"Reviewer-model", "Reviewer-provider", map[string]any{"reasoning_effort": "high", "service_tier": "normal"}})
}
