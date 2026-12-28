package hermesx

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/pgtest"
)

func newTestSvc(t *testing.T, client *http.Client) *Service {
	t.Helper()
	st, err := store.Open(context.Background(), pgtest.URL(t))
	if err != nil {
		t.Fatalf("open store: %v", err)
	}
	t.Cleanup(func() { _ = st.Close() })
	kek := make([]byte, 32)
	for i := range kek {
		kek[i] = byte(i + 1)
	}
	env, err := crypto.NewEnvelope(kek)
	if err != nil {
		t.Fatalf("envelope: %v", err)
	}
	return New(st.DB, env, client, client)
}

func TestNormalizeAndEndpointURL(t *testing.T) {
	u, err := NormalizeBaseURL("https://hermes.example.com/v1/", false)
	if err != nil || u != "https://hermes.example.com" {
		t.Fatalf("got %q, %v", u, err)
	}
	if _, err := NormalizeBaseURL("http://127.0.0.1:8642", false); err == nil {
		t.Fatalf("expected plain http rejected without allowPrivate")
	}
	u, err = NormalizeBaseURL("http://127.0.0.1:8642/v1", true)
	if err != nil || u != "http://127.0.0.1:8642" {
		t.Fatalf("got %q, %v", u, err)
	}

	if got := EndpointURL("http://127.0.0.1:8642", "", "/v1/models", ""); got != "http://127.0.0.1:8642/v1/models" {
		t.Fatalf("default endpoint mismatch: %s", got)
	}
	if got := EndpointURL("http://127.0.0.1:8642", "default", "/v1/models", ""); got != "http://127.0.0.1:8642/v1/models" {
		t.Fatalf("default slug mismatch: %s", got)
	}
	if got := EndpointURL("http://127.0.0.1:8642", "coder", "/v1/chat/completions", ""); got != "http://127.0.0.1:8642/p/coder/v1/chat/completions" {
		t.Fatalf("multiplexed endpoint mismatch: %s", got)
	}
	if got := EndpointURL("http://127.0.0.1:8642/p/coder", "coder", "/api/model/options", "refresh=1"); got != "http://127.0.0.1:8642/p/coder/api/model/options?refresh=1" {
		t.Fatalf("already-prefixed endpoint mismatch: %s", got)
	}
}

func TestProfileCRUDAndKeyPreservation(t *testing.T) {
	svc := newTestSvc(t, http.DefaultClient)
	ctx := context.Background()

	p1, err := svc.Save(ctx, Spec{
		Name:         "Default Agent",
		Description:  "General assistant",
		Color:        "sky",
		BaseURL:      "http://127.0.0.1:8642/v1",
		APIKey:       "secret-default-key",
		AllowPrivate: true,
	})
	if err != nil {
		t.Fatalf("save p1: %v", err)
	}
	if !p1.IsDefault || p1.BaseURL != "http://127.0.0.1:8642" {
		t.Fatalf("unexpected p1: %+v", p1)
	}

	p2, err := svc.Save(ctx, Spec{
		Name:         "Coder",
		Slug:         "coder",
		Description:  "Writes & reviews code",
		Color:        "violet",
		BaseURL:      "http://127.0.0.1:8642",
		APIKey:       "secret-coder-key",
		AllowPrivate: true,
	})
	if err != nil {
		t.Fatalf("save p2: %v", err)
	}

	// Update p2 without supplying APIKey -> must preserve original key.
	p2Upd, err := svc.Save(ctx, Spec{
		ID:              p2.ID,
		Name:            "Coder Pro",
		Slug:            "coder",
		Description:     "Senior coder",
		Color:           "teal",
		BaseURL:         "http://127.0.0.1:8642",
		AllowPrivate:    true,
		DefaultProvider: "openrouter",
		DefaultModel:    "anthropic/claude-sonnet-4.6",
		ReasoningEffort: "high",
		ServiceTier:     "fast",
	})
	if err != nil {
		t.Fatalf("update p2: %v", err)
	}
	if p2Upd.Name != "Coder Pro" || p2Upd.DefaultModel != "anthropic/claude-sonnet-4.6" {
		t.Fatalf("unexpected updated p2: %+v", p2Upd)
	}
	rec, err := svc.loadOne(ctx, p2.ID)
	if err != nil || rec.key != "secret-coder-key" {
		t.Fatalf("key was not preserved: %q, %v", rec.key, err)
	}

	list, err := svc.List(ctx)
	if err != nil || len(list) != 2 {
		t.Fatalf("list: %d, %v", len(list), err)
	}

	if err := svc.Delete(ctx, p1.ID); err != nil {
		t.Fatalf("delete p1: %v", err)
	}
	list, _ = svc.List(ctx)
	if len(list) != 1 || !list[0].IsDefault {
		t.Fatalf("expected p2 promoted to default: %+v", list)
	}
}

func TestProbeModelsAndTextDeltas(t *testing.T) {
	var seenSessionID, seenSessionKey, seenPath string
	var seenBody map[string]any
	var mu sync.Mutex // the probe sends several requests at once

	fake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		auth := r.Header.Get("Authorization")
		mu.Lock()
		seenPath = r.URL.Path
		mu.Unlock()
		if auth != "Bearer coder-token-123" {
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte(`{"error":"unauthorized"}`))
			return
		}
		switch r.URL.Path {
		case "/p/coder/v1/models":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"data":[{"id":"coder"}]}`))
		case "/p/coder/v1/capabilities":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"model":"coder","features":{"chat_completions":true,"reasoning_streaming":true,"run_approval":true}}`))
		case "/p/coder/health/detailed":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"status":"ok","configured_model":"anthropic/claude-sonnet-4.6"}`))
		case "/p/coder/api/model/options":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"current":{"provider":"openrouter","model":"anthropic/claude-sonnet-4.6"},"providers":[{"slug":"openrouter","label":"OpenRouter","models":[{"id":"anthropic/claude-sonnet-4.6","label":"Claude Sonnet 4.6","vision":true,"reasoning":true}]}]}`))
		case "/p/coder/v1/chat/completions":
			seenSessionID = r.Header.Get("X-Hermes-Session-Id")
			seenSessionKey = r.Header.Get("X-Hermes-Session-Key")
			_ = json.NewDecoder(r.Body).Decode(&seenBody)
			w.Header().Set("Content-Type", "text/event-stream")
			w.Header().Set("X-Hermes-Session-Id", "sess-echo-99")
			w.WriteHeader(http.StatusOK)
			fl, _ := w.(http.Flusher)
			frames := []string{
				": keepalive\n\n",
				"event: hermes.tool.progress\ndata: {\"tool\":\"terminal\",\"emoji\":\"💻\",\"label\":\"ls -la\",\"toolCallId\":\"tc_1\",\"status\":\"running\"}\n\n",
				"event: hermes.tool.progress\ndata: {\"tool\":\"terminal\",\"emoji\":\"💻\",\"label\":\"ls -la\",\"toolCallId\":\"tc_1\",\"status\":\"completed\"}\n\n",
				"data: {\"id\":\"chatcmpl-1\",\"choices\":[{\"delta\":{\"reasoning_content\":\"Checking repo files...\"}}]}\n\n",
				"data: {\"id\":\"chatcmpl-1\",\"choices\":[{\"delta\":{\"content\":\"Hello \"}}]}\n\n",
				"data: {\"id\":\"chatcmpl-1\",\"choices\":[{\"delta\":{\"content\":\"from Hermes!\"},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":12,\"completion_tokens\":8,\"total_tokens\":20},\"runtime\":{\"provider\":\"openrouter\",\"model\":\"anthropic/claude-sonnet-4.6\"}}\n\n",
				"data: [DONE]\n\n",
			}
			for _, f := range frames {
				_, _ = fmt.Fprint(w, f)
				if fl != nil {
					fl.Flush()
				}
			}
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer fake.Close()

	svc := newTestSvc(t, fake.Client())
	ctx := context.Background()
	p, err := svc.Save(ctx, Spec{
		Name:         "Coder",
		Slug:         "coder",
		BaseURL:      fake.URL,
		APIKey:       "coder-token-123",
		AllowPrivate: true,
		SystemPrompt: "Be concise.",
	})
	if err != nil {
		t.Fatalf("save: %v", err)
	}

	tr, err := svc.Test(ctx, p.ID)
	if err != nil || !tr.OK || tr.Model != "coder" {
		t.Fatalf("test failed: %+v, %v", tr, err)
	}

	code, mbody, err := svc.Models(ctx, p.ID, true)
	if err != nil || code != 200 || !strings.Contains(string(mbody), "claude-sonnet-4.6") {
		t.Fatalf("models failed: %d %s %v", code, string(mbody), err)
	}

	var text strings.Builder
	userMsg := json.RawMessage(`{"role":"user","content":[{"type":"text","text":"What is in this screenshot?"},{"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0K","detail":"high"}}]}`)
	err = svc.StreamTextDeltas(ctx, p.ID, ChatStreamRequest{
		SessionID:    "sess-1",
		SessionKey:   "nyxholm:coder:main",
		Model:        "anthropic/claude-sonnet-4.6",
		Provider:     "openrouter",
		ModelOptions: map[string]any{"reasoning_effort": "medium"},
		Messages:     []json.RawMessage{userMsg},
	}, func(d string) { text.WriteString(d) })
	if err != nil {
		t.Fatalf("stream chat: %v", err)
	}
	if seenPath != "/p/coder/v1/chat/completions" || seenSessionID != "sess-1" || seenSessionKey != "nyxholm:coder:main" {
		t.Fatalf("unexpected headers/path: path=%s sid=%s skey=%s", seenPath, seenSessionID, seenSessionKey)
	}
	if seenBody["provider"] != "openrouter" || seenBody["model"] != "anthropic/claude-sonnet-4.6" {
		t.Fatalf("unexpected body: %+v", seenBody)
	}
	if text.String() != "Hello from Hermes!" {
		t.Fatalf("stream text = %q", text.String())
	}
}

func TestDisplayRenameKeepsConnection(t *testing.T) {
	ctx := context.Background()
	svc := newTestSvc(t, http.DefaultClient)

	p1, err := svc.Save(ctx, Spec{
		Name: "Coder", Slug: "hermes-coder", BaseURL: "http://127.0.0.1:8642",
		APIKey: "secret-1", AllowPrivate: true, Color: "sky",
	})
	if err != nil {
		t.Fatal(err)
	}

	// Display-only rename must NOT alter slug or baseUrl.
	renamed, err := svc.UpdateProfileDisplay(ctx, p1.ID, "Dev Utama (Preview)", "Khusus review PR", "violet")
	if err != nil {
		t.Fatal(err)
	}
	if renamed.Name != "Dev Utama (Preview)" || renamed.Slug != "hermes-coder" || renamed.BaseURL != "http://127.0.0.1:8642" || renamed.Color != "violet" {
		t.Fatalf("unexpected display rename result: %+v", renamed)
	}

}

func TestProbeRejectsDashboardAndConflictingProfile(t *testing.T) {
	var loginRequests int
	fake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/p/social-agency/v1/models":
			http.Redirect(w, r, "/login", http.StatusFound)
		case "/login":
			loginRequests++
			_, _ = fmt.Fprint(w, "<html>Sign in</html>")
		case "/v1/models":
			_, _ = fmt.Fprint(w, "<html>Dashboard</html>")
		default:
			http.NotFound(w, r)
		}
	}))
	defer fake.Close()
	svc := newTestSvc(t, fake.Client())
	for _, tc := range []struct{ path, detail string }{
		{"/p/social-agency/v1", "redirected"},
		{"/v1", "did not return JSON"},
	} {
		got, err := svc.TestRaw(context.Background(), fake.URL+tc.path, "", "test-key", true)
		if err != nil || got.OK || !strings.Contains(got.Error, tc.detail) {
			t.Fatalf("%s: %+v, %v", tc.path, got, err)
		}
	}
	if loginRequests != 0 {
		t.Fatalf("Hermes client followed the dashboard redirect")
	}
	if _, err := svc.TestRaw(context.Background(), fake.URL+"/p/social-agency/v1", "default", "test-key", true); !errors.Is(err, ErrBadConfig) {
		t.Fatalf("conflicting URL and slug accepted: %v", err)
	}
}

func TestRedactHermesKeyWithoutChangingJSONTypes(t *testing.T) {
	out := redactJSON([]byte(`{"enabled":true,"message":"secret: \u0074rue","skipped":false}`), "true")
	var data struct {
		Enabled bool
		Message string
	}
	if err := json.Unmarshal(out, &data); err != nil || !data.Enabled || data.Message != "secret: [redacted]" {
		t.Fatalf("redacted JSON: %s, %v", out, err)
	}
}

func TestProvisionHermesProfileKeepsIdentityAndVerifiesExpectedModel(t *testing.T) {
	fake := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/p/social-agency/v1/models" {
			http.NotFound(w, r)
			return
		}
		if r.Header.Get("Authorization") != "Bearer rotated-social-key" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		_, _ = fmt.Fprint(w, `{"data":[{"id":"social-agency"}]}`)
	}))
	defer fake.Close()
	svc := newTestSvc(t, fake.Client())
	ctx := context.Background()
	original, err := svc.Save(ctx, Spec{
		Name: "My Social Agent", Slug: "social-agency", BaseURL: fake.URL,
		APIKey: "old-social-key",
	})
	if err != nil {
		t.Fatal(err)
	}
	spec := Spec{
		Name: "Social Agency", Slug: "social-agency", BaseURL: fake.URL + "/p/social-agency/v1",
		APIKey: "rotated-social-key", DefaultModel: "wrong-model",
	}
	if err := svc.ProvisionProfile(ctx, spec); err != nil {
		t.Fatal(err)
	}
	if probe, err := svc.Test(ctx, original.ID); err != nil || probe.OK || !strings.Contains(probe.Error, "not listed") {
		t.Fatalf("unexpected response for an unadvertised model: %+v, %v", probe, err)
	}
	spec.DefaultModel = "social-agency"
	if err := svc.ProvisionProfile(ctx, spec); err != nil {
		t.Fatal(err)
	}
	if probe, err := svc.Test(ctx, original.ID); err != nil || !probe.OK || probe.Model != spec.DefaultModel {
		t.Fatalf("model probe after rotation: %+v, %v", probe, err)
	}
	profiles, err := svc.List(ctx)
	if err != nil || len(profiles) != 1 || profiles[0].ID != original.ID || profiles[0].Name != original.Name {
		t.Fatalf("profile identity after rotation: %+v, %v", profiles, err)
	}
}

func TestHermesChatRetryRespectsExecutionBoundary(t *testing.T) {
	for _, tc := range []struct {
		name   string
		status int
		calls  int32
	}{
		{"rate limit", http.StatusTooManyRequests, 2},
		{"proxy timeout", http.StatusGatewayTimeout, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls atomic.Int32
			fake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Idempotency-Key") != "same-chat-request" {
					t.Error("idempotency key changed between attempts")
				}
				if calls.Add(1) == 1 {
					w.WriteHeader(tc.status)
					return
				}
				_, _ = fmt.Fprint(w, `{"choices":[{"message":{"role":"assistant","content":"OK"}}]}`)
			}))
			defer fake.Close()
			svc := newTestSvc(t, fake.Client())
			ctx := context.Background()
			profile, err := svc.Save(ctx, Spec{Name: "Retry", BaseURL: fake.URL, APIKey: "test-key", AllowPrivate: true})
			if err != nil {
				t.Fatal(err)
			}
			_, err = svc.CompleteChat(ctx, profile.ID, ChatStreamRequest{
				IdempotencyKey: "same-chat-request",
				Messages:       []json.RawMessage{json.RawMessage(`{"role":"user","content":"Hello"}`)},
			})
			if calls.Load() != tc.calls {
				t.Fatalf("got %d requests, want %d", calls.Load(), tc.calls)
			}
			var upstream *UpstreamError
			if tc.calls == 1 && (!errors.As(err, &upstream) || upstream.Status != tc.status) {
				t.Fatalf("expected the original status without retry: %v", err)
			}
			if tc.calls > 1 && err != nil {
				t.Fatalf("chat did not recover from rate limiting: %v", err)
			}
		})
	}
}
