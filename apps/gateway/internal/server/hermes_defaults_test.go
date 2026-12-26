package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
)

func TestHermesSharedDefaults(t *testing.T) {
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
		w.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprint(w, `{"choices":[{"message":{"role":"assistant","content":"Reply"}}]}`)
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

	start := func(profile string, in hermesx.ChatStreamRequest) {
		t.Helper()
		in.Messages = []json.RawMessage{json.RawMessage(`{"role":"user","content":"Work"}`)}
		if _, err := h.wired.HermesSvc.CompleteChat(context.Background(), profile, in); err != nil {
			t.Fatal(err)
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
	shared := selection{"shared-model", "shared-provider", map[string]any{"reasoning_effort": "low", "service_tier": "fast"}}
	for _, id := range []string{leader, reviewer} {
		start(id, hermesx.ChatStreamRequest{})
		expectRequest(shared)
	}
	off := map[string]any{"enabled": false}
	start(leader, hermesx.ChatStreamRequest{Model: "manual-model", ModelOptions: map[string]any{"reasoning": off}})
	expectRequest(selection{"manual-model", "", map[string]any{"reasoning": off, "service_tier": "fast"}})
	set(map[string]string{}, http.StatusOK)
	start(reviewer, hermesx.ChatStreamRequest{})
	expectRequest(selection{"Reviewer-model", "Reviewer-provider", map[string]any{"reasoning_effort": "high", "service_tier": "normal"}})
}
