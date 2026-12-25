package server

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestHermesProfilesProxyAndStream(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)

	fake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer hermes-secret-key" {
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte(`{"error":"unauthorized"}`))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/v1/models":
			_, _ = w.Write([]byte(`{"data":[{"id":"hermes-agent"}]}`))
		case "/v1/capabilities":
			_, _ = w.Write([]byte(`{"model":"hermes-agent","features":{"chat_completions":true,"reasoning_streaming":true}}`))
		case "/health/detailed":
			_, _ = w.Write([]byte(`{"status":"ok"}`))
		case "/api/model/options":
			_, _ = w.Write([]byte(`{"providers":[{"slug":"openrouter","label":"OpenRouter","models":[{"id":"anthropic/claude-sonnet-4.6"}]}]}`))
		case "/api/sessions":
			if r.Method == http.MethodPost {
				_, _ = w.Write([]byte(`{"id":"sess_new","title":"New Chat","source":"api"}`))
				return
			}
			_, _ = w.Write([]byte(`{"sessions":[{"id":"sess_new","title":"New Chat","source":"api"}]}`))
		case "/v1/skills":
			_, _ = w.Write([]byte(`[{"name":"code-review","description":"Reviews PRs","category":"dev"}]`))
		case "/v1/chat/completions":
			w.Header().Set("Content-Type", "text/event-stream")
			w.Header().Set("X-Hermes-Session-Id", "sess_new")
			w.WriteHeader(http.StatusOK)
			_, _ = fmt.Fprint(w, "data: {\"id\":\"cmpl_1\",\"choices\":[{\"delta\":{\"content\":\"Halo dari Hermes!\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	t.Cleanup(fake.Close)

	// Unauthenticated request blocked
	if r := h.do("GET", "/v1/hermes/profiles", nil, nil); r.status != 401 {
		t.Fatalf("profiles needs session: %d", r.status)
	}
	// Creating profile requires step-up
	spec := map[string]any{
		"name":         "Main Hermes",
		"description":  "Daily ops agent",
		"color":        "sky",
		"baseUrl":      fake.URL,
		"apiKey":       "hermes-secret-key",
		"allowPrivate": true,
	}
	if r := h.do("POST", "/v1/hermes/profiles", spec, hdr); r.status != 403 {
		t.Fatalf("create profile needs step-up: %d", r.status)
	}
	// A signed-in browser can test and save its profile without another passkey challenge.
	grant := h.do("POST", "/v1/auth/stepup/begin?allowTrusted=true", nil, hdr)
	if grant.status != 201 {
		t.Fatalf("operational token: %d %s", grant.status, grant.body)
	}
	su := bearer(access)
	su["X-StepUp"] = grant.json(t)["token"].(string)
	if r := h.do("POST", "/v1/hermes/test", spec, su); r.status != 200 || !strings.Contains(string(r.body), `"ok":true`) {
		t.Fatalf("test unsaved profile: %d %s", r.status, r.body)
	}
	created := h.do("POST", "/v1/hermes/profiles", spec, su)
	if created.status != 200 || strings.Contains(string(created.body), "hermes-secret-key") {
		t.Fatalf("create profile: %d %s", created.status, created.body)
	}
	var prof struct {
		ID string `json:"id"`
	}
	if err := json.Unmarshal(created.body, &prof); err != nil || prof.ID == "" {
		t.Fatalf("decode profile: %v %s", err, created.body)
	}

	// Test profile probe
	if r := h.do("POST", "/v1/hermes/profiles/"+prof.ID+"/test", map[string]any{}, hdr); r.status != 200 || !strings.Contains(string(r.body), `"ok":true`) {
		t.Fatalf("test profile: %d %s", r.status, r.body)
	}
	// Models discovery
	if r := h.do("GET", "/v1/hermes/profiles/"+prof.ID+"/models", nil, hdr); r.status != 200 || !strings.Contains(string(r.body), "claude-sonnet-4.6") {
		t.Fatalf("models: %d %s", r.status, r.body)
	}
	// Allowlisted proxy works, disallowed path rejected
	if r := h.do("GET", "/v1/hermes/profiles/"+prof.ID+"/proxy/v1/skills", nil, hdr); r.status != 200 || !strings.Contains(string(r.body), "code-review") {
		t.Fatalf("skills proxy: %d %s", r.status, r.body)
	}
	if r := h.do("GET", "/v1/hermes/profiles/"+prof.ID+"/proxy/api/fs/etc/passwd", nil, hdr); r.status != 403 {
		t.Fatalf("disallowed path must be 403: %d", r.status)
	}
	// Chat stream works
	chatReq := map[string]any{
		"sessionId": "sess_new",
		"messages":  []map[string]any{{"role": "user", "content": "Halo"}},
	}
	if r := h.do("POST", "/v1/hermes/profiles/"+prof.ID+"/chat/stream", chatReq, hdr); r.status != 200 || !strings.Contains(string(r.body), "Halo dari Hermes!") {
		t.Fatalf("chat stream: %d %s", r.status, r.body)
	}

	// Permanent local sessions, messages, and artifacts endpoints
	cs := h.do("POST", "/v1/hermes/profiles/"+prof.ID+"/sessions", map[string]any{"title": "Rencana Deploy", "hermesSessionId": "sess_new"}, hdr)
	if cs.status != 200 {
		t.Fatalf("create local session: %d %s", cs.status, cs.body)
	}
	var ls struct {
		ID string `json:"id"`
	}
	if err := json.Unmarshal(cs.body, &ls); err != nil || ls.ID == "" {
		t.Fatalf("decode local session: %v %s", err, cs.body)
	}
	if r := h.do("POST", "/v1/hermes/profiles/"+prof.ID+"/sessions/"+ls.ID+"/messages", map[string]any{
		"id": "m1", "role": "user", "content": "Buatkan checklist deploy",
	}, hdr); r.status != 200 {
		t.Fatalf("save message: %d %s", r.status, r.body)
	}
	artRes := h.do("POST", "/v1/hermes/profiles/"+prof.ID+"/sessions/"+ls.ID+"/artifacts", map[string]any{
		"messageId": "m1", "identifier": "deploy-checklist", "title": "Checklist Deploy", "kind": "markdown", "content": "# Checklist\n- [x] Build",
	}, hdr)
	if artRes.status != 200 || !strings.Contains(string(artRes.body), `"version":1`) {
		t.Fatalf("save artifact: %d %s", artRes.status, artRes.body)
	}
	if r := h.do("GET", "/v1/hermes/profiles/"+prof.ID+"/sessions/"+ls.ID+"/artifacts", nil, hdr); r.status != 200 || !strings.Contains(string(r.body), "Checklist Deploy") {
		t.Fatalf("list artifacts: %d %s", r.status, r.body)
	}
	// Manual delete removes session
	if r := h.do("DELETE", "/v1/hermes/profiles/"+prof.ID+"/sessions/"+ls.ID, nil, hdr); r.status != 204 {
		t.Fatalf("delete local session: %d %s", r.status, r.body)
	}
}

func TestHermesMultiplexedProxyEndToEnd(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)
	grant := h.do("POST", "/v1/auth/stepup/begin?allowTrusted=true", nil, hdr)
	if grant.status != http.StatusCreated {
		t.Fatalf("profile configuration authorization: HTTP %d", grant.status)
	}
	hdr["X-StepUp"] = grant.json(t)["token"].(string)

	const socialPrefix = "/p/social-agency"
	release := make(chan struct{})
	fake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		path := r.URL.Path
		model, key, reply := "hermes-agent", "test-default-key", "DEFAULT_OK"
		if strings.HasPrefix(path, socialPrefix+"/") {
			path = strings.TrimPrefix(path, socialPrefix)
			model, key, reply = "social-agency", "test-social-key", "SOCIAL_OK"
		}
		if path == "/health" {
			writeJSON(w, http.StatusOK, map[string]string{"status": "ok", "platform": "hermes-agent"})
			return
		}
		if r.Header.Get("Authorization") != "Bearer "+key {
			http.Error(w, "Invalid gateway API key", http.StatusUnauthorized)
			return
		}
		switch path {
		case "/v1/models":
			writeJSON(w, http.StatusOK, map[string]any{"data": []map[string]string{{"id": model}}})
		case "/v1/chat/completions":
			var in struct {
				Model  string
				Stream bool
			}
			if json.NewDecoder(r.Body).Decode(&in) != nil || in.Model != model || r.Header.Get("Idempotency-Key") == "" {
				http.Error(w, "Unexpected chat request", http.StatusBadRequest)
				return
			}
			session := r.Header.Get("X-Hermes-Session-Id")
			if !strings.HasPrefix(session, model+"-") {
				http.Error(w, "Unexpected conversation", http.StatusBadRequest)
				return
			}
			w.Header().Set("X-Hermes-Session-Id", session)
			if !in.Stream {
				writeJSON(w, http.StatusOK, map[string]any{
					"id": "chat-test", "model": model,
					"choices": []map[string]any{{"message": map[string]string{"role": "assistant", "content": reply}}},
				})
				return
			}
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"first\"}}]}\n\n")
			_ = http.NewResponseController(w).Flush()
			select {
			case <-r.Context().Done():
				return
			case <-release:
			}
			_, _ = fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"second\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer fake.Close()

	pathByModel := map[string]string{}
	for _, profile := range []struct{ model, slug, suffix, key, otherKey, want string }{
		{"hermes-agent", "default", "/v1", "test-default-key", "test-social-key", "DEFAULT_OK"},
		{"social-agency", "", socialPrefix + "/v1/", "test-social-key", "test-default-key", "SOCIAL_OK"},
	} {
		t.Run(profile.model, func(t *testing.T) {
			spec := map[string]any{
				"name": profile.model, "slug": profile.slug, "baseUrl": fake.URL + profile.suffix,
				"apiKey": profile.otherKey, "allowPrivate": true,
			}
			cross := h.do("POST", "/v1/hermes/test", spec, hdr)
			if cross.status != 200 || cross.json(t)["ok"] != false || !strings.Contains(string(cross.body), "rejected") {
				t.Fatalf("the other profile's key should be rejected: HTTP %d", cross.status)
			}
			spec["apiKey"] = profile.key
			probe := h.do("POST", "/v1/hermes/test", spec, hdr)
			probeResult := probe.json(t)
			health, _ := probeResult["health"].(map[string]any)
			if probe.status != 200 || probeResult["model"] != profile.model || probeResult["ok"] != true || health["status"] != "ok" {
				t.Fatalf("model probe: HTTP %d %s", probe.status, probe.body)
			}
			saved := h.do("POST", "/v1/hermes/profiles", spec, hdr)
			if saved.status != 200 || strings.Contains(string(saved.body), profile.key) {
				t.Fatalf("save profile: HTTP %d", saved.status)
			}
			path := "/v1/hermes/profiles/" + saved.json(t)["id"].(string)
			pathByModel[profile.model] = path
			models := h.do("GET", path+"/models", nil, bearer(access))
			if models.status != 200 || !strings.Contains(string(models.body), profile.model) {
				t.Fatalf("model list: HTTP %d %s", models.status, models.body)
			}
			request := map[string]any{
				"sessionId": profile.model + "-session", "messages": []map[string]string{{"role": "user", "content": "Say OK"}},
			}
			if signedOut := h.do("POST", path+"/chat", request, nil); signedOut.status != http.StatusUnauthorized {
				t.Fatalf("chat must require an app session: HTTP %d", signedOut.status)
			}
			invalid := map[string]any{"messages": []map[string]string{{"role": "tool", "content": "unexpected"}}}
			if bad := h.do("POST", path+"/chat", invalid, bearer(access)); bad.status != http.StatusBadRequest {
				t.Fatalf("invalid chat role must fail before reaching Hermes: HTTP %d", bad.status)
			}
			for range 2 {
				chat := h.do("POST", path+"/chat", request, bearer(access))
				if chat.status != 200 || !strings.Contains(string(chat.body), profile.want) || chat.json(t)["sessionId"] != request["sessionId"] {
					t.Fatalf("non-streaming chat: HTTP %d %s", chat.status, chat.body)
				}
			}
			t.Logf("model lookup HTTP %d, non-streaming chat HTTP 200 (%s), cross-key rejected", models.status, profile.want)
		})
	}
	path := pathByModel["social-agency"]
	req, err := http.NewRequest(http.MethodPost, h.srv.URL+path+"/chat/stream", strings.NewReader(
		`{"sessionId":"social-agency-sse","messages":[{"role":"user","content":"Stream"}]}`,
	))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+access)
	req.Header.Set("Origin", appOr)
	client := &http.Client{Timeout: 10 * time.Second}
	res, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if res.StatusCode != 200 || res.Header.Get("Content-Type") != "text/event-stream" {
		t.Fatalf("SSE: HTTP %d %q", res.StatusCode, res.Header.Get("Content-Type"))
	}
	reader := bufio.NewReader(res.Body)
	for {
		line, err := reader.ReadString('\n')
		if err != nil {
			t.Fatalf("first chunk was not delivered while upstream was still open: %v", err)
		}
		if strings.Contains(line, `"text":"first"`) {
			break
		}
	}
	close(release)
	rest, err := io.ReadAll(reader)
	if err != nil || !strings.Contains(string(rest), `"text":"second"`) || !strings.Contains(string(rest), "event: done") {
		t.Fatalf("stream completion: %s %v", rest, err)
	}
	t.Log("SSE HTTP 200; first chunk arrived before the upstream could send the second")
}
