package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestHermesProfilesAndModels(t *testing.T) {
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
	// The general chat surface is gone
	if r := h.do("POST", "/v1/hermes/profiles/"+prof.ID+"/chat/stream", map[string]any{}, hdr); r.status != 404 {
		t.Fatalf("chat must not exist: %d", r.status)
	}
}

func TestHermesMultiplexedProfiles(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)
	grant := h.do("POST", "/v1/auth/stepup/begin?allowTrusted=true", nil, hdr)
	if grant.status != http.StatusCreated {
		t.Fatalf("profile configuration authorization: HTTP %d", grant.status)
	}
	hdr["X-StepUp"] = grant.json(t)["token"].(string)

	const socialPrefix = "/p/social-agency"
	fake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		path := r.URL.Path
		model, key := "hermes-agent", "test-default-key"
		if strings.HasPrefix(path, socialPrefix+"/") {
			path = strings.TrimPrefix(path, socialPrefix)
			model, key = "social-agency", "test-social-key"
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
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer fake.Close()

	for _, profile := range []struct{ model, slug, suffix, key, otherKey string }{
		{"hermes-agent", "default", "/v1", "test-default-key", "test-social-key"},
		{"social-agency", "", socialPrefix + "/v1/", "test-social-key", "test-default-key"},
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
			models := h.do("GET", path+"/models", nil, bearer(access))
			if models.status != 200 || !strings.Contains(string(models.body), profile.model) {
				t.Fatalf("model list: HTTP %d %s", models.status, models.body)
			}
		})
	}
}
