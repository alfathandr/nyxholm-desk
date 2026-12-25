package hermesx

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

func newTestSvc(t *testing.T, client *http.Client) *Service {
	t.Helper()
	st, err := store.Open(context.Background(), ":memory:")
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

func TestRouteAllowed(t *testing.T) {
	allowed := [][2]string{
		{"GET", "/health"},
		{"GET", "/health/detailed"},
		{"GET", "/v1/capabilities"},
		{"GET", "/v1/models"},
		{"GET", "/v1/skills"},
		{"GET", "/v1/toolsets"},
		{"GET", "/api/sessions"},
		{"POST", "/api/sessions"},
		{"PATCH", "/api/sessions/sess_123"},
		{"DELETE", "/api/sessions/sess_123"},
		{"GET", "/api/sessions/sess_123/messages"},
		{"POST", "/api/sessions/sess_123/fork"},
		{"GET", "/api/jobs"},
		{"POST", "/api/jobs/job-1/run"},
		{"POST", "/api/jobs/job-1/pause"},
		{"POST", "/api/jobs/job-1/resume"},
		{"GET", "/v1/runs/run_abc"},
		{"POST", "/v1/runs/run_abc/stop"},
		{"POST", "/v1/runs/run_abc/approval"},
		{"POST", "/v1/runs/run_abc/clarify"},
	}
	for _, tc := range allowed {
		if !RouteAllowed(tc[0], tc[1]) {
			t.Errorf("expected allowed: %s %s", tc[0], tc[1])
		}
	}
	denied := [][2]string{
		{"GET", "/api/fs/etc/passwd"},
		{"GET", "/api/sessions/../env"},
		{"POST", "/api/config"},
		{"DELETE", "/v1/models"},
		{"GET", "/.env"},
	}
	for _, tc := range denied {
		if RouteAllowed(tc[0], tc[1]) {
			t.Errorf("expected denied: %s %s", tc[0], tc[1])
		}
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

func TestProbeModelsAndStreamChat(t *testing.T) {
	var seenAuth, seenSessionID, seenSessionKey, seenPath string
	var seenBody map[string]any

	fake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seenAuth = r.Header.Get("Authorization")
		seenPath = r.URL.Path
		if seenAuth != "Bearer coder-token-123" {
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

	rec := httptest.NewRecorder()
	userMsg := json.RawMessage(`{"role":"user","content":[{"type":"text","text":"What is in this screenshot?"},{"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0K","detail":"high"}}]}`)
	err = svc.StreamChat(ctx, p.ID, ChatStreamRequest{
		SessionID:    "sess-1",
		SessionKey:   "nyxholm:coder:main",
		Model:        "anthropic/claude-sonnet-4.6",
		Provider:     "openrouter",
		ModelOptions: map[string]any{"reasoning_effort": "medium"},
		Messages:     []json.RawMessage{userMsg},
	}, rec)
	if err != nil {
		t.Fatalf("stream chat: %v", err)
	}
	if seenPath != "/p/coder/v1/chat/completions" || seenSessionID != "sess-1" || seenSessionKey != "nyxholm:coder:main" {
		t.Fatalf("unexpected headers/path: path=%s sid=%s skey=%s", seenPath, seenSessionID, seenSessionKey)
	}
	if seenBody["provider"] != "openrouter" || seenBody["model"] != "anthropic/claude-sonnet-4.6" {
		t.Fatalf("unexpected body: %+v", seenBody)
	}
	out := rec.Body.String()
	for _, want := range []string{
		"event: meta",
		"sess-echo-99",
		"event: tool",
		"\"tool\":\"terminal\"",
		"event: reasoning",
		"Checking repo files...",
		"event: delta",
		"Hello ",
		"from Hermes!",
		"event: done",
		"\"finishReason\":\"stop\"",
	} {
		if !strings.Contains(out, want) {
			t.Fatalf("stream output missing %q:\n%s", want, out)
		}
	}
}

func TestLocalSessionsMessagesAndArtifacts(t *testing.T) {
	svc := newTestSvc(t, http.DefaultClient)
	ctx := context.Background()

	p, err := svc.Save(ctx, Spec{
		Name:         "Architect",
		BaseURL:      "http://127.0.0.1:8642",
		APIKey:       "key-arch-123",
		AllowPrivate: true,
	})
	if err != nil {
		t.Fatalf("save profile: %v", err)
	}

	sess, err := svc.CreateLocalSession(ctx, p.ID, "", "remote-1", "nyxholm", "claude-sonnet-4.6", "openrouter")
	if err != nil {
		t.Fatalf("create session: %v", err)
	}

	// Save user and assistant messages -> auto-title from first user message.
	if _, err := svc.SaveLocalMessage(ctx, p.ID, sess.ID, StoredMessage{
		ID:      "u1",
		Role:    "user",
		Content: "Buatkan arsitektur sistem backup",
	}); err != nil {
		t.Fatalf("save user msg: %v", err)
	}
	if _, err := svc.SaveLocalMessage(ctx, p.ID, sess.ID, StoredMessage{
		ID:      "a1",
		Role:    "assistant",
		Content: "Berikut rancangannya.",
	}); err != nil {
		t.Fatalf("save assistant msg: %v", err)
	}

	// Save versioned artifacts per session.
	a1, err := svc.SaveArtifact(ctx, p.ID, sess.ID, Artifact{
		MessageID:  "a1",
		Identifier: "backup-plan",
		Title:      "Backup Architecture Plan",
		Kind:       "markdown",
		Content:    "# Backup Plan v1",
	})
	if err != nil || a1.Version != 1 {
		t.Fatalf("save artifact v1: %+v, %v", a1, err)
	}
	// Identical content is idempotent (no duplicate version).
	a1Dup, err := svc.SaveArtifact(ctx, p.ID, sess.ID, Artifact{
		MessageID:  "a1",
		Identifier: "backup-plan",
		Title:      "Backup Architecture Plan",
		Kind:       "markdown",
		Content:    "# Backup Plan v1",
	})
	if err != nil || a1Dup.ID != a1.ID || a1Dup.Version != 1 {
		t.Fatalf("expected idempotent v1: %+v, %v", a1Dup, err)
	}
	// Updated content creates version 2.
	a2, err := svc.SaveArtifact(ctx, p.ID, sess.ID, Artifact{
		MessageID:  "a1",
		Identifier: "backup-plan",
		Title:      "Backup Architecture Plan",
		Kind:       "markdown",
		Content:    "# Backup Plan v2 with R2",
	})
	if err != nil || a2.Version != 2 {
		t.Fatalf("save artifact v2: %+v, %v", a2, err)
	}

	list, err := svc.ListLocalSessions(ctx, p.ID)
	if err != nil || len(list) != 1 || list[0].MessageCount != 2 || list[0].ArtifactCount != 1 || list[0].Title != "Buatkan arsitektur sistem backup" {
		t.Fatalf("unexpected local sessions: %+v, %v", list, err)
	}
	msgs, err := svc.ListLocalMessages(ctx, p.ID, sess.ID)
	if err != nil || len(msgs) != 2 {
		t.Fatalf("unexpected messages: %d, %v", len(msgs), err)
	}
	arts, err := svc.ListArtifacts(ctx, p.ID, sess.ID)
	if err != nil || len(arts) != 2 || arts[0].Version != 2 {
		t.Fatalf("unexpected artifacts: %+v, %v", arts, err)
	}

	// Manual delete of one artifact version leaves v1 intact.
	if err := svc.DeleteArtifact(ctx, p.ID, sess.ID, a2.ID); err != nil {
		t.Fatalf("delete artifact: %v", err)
	}
	arts, _ = svc.ListArtifacts(ctx, p.ID, sess.ID)
	if len(arts) != 1 || arts[0].Version != 1 {
		t.Fatalf("expected only v1 remaining: %+v", arts)
	}

	// Explicit manual deletion of session cascades messages and artifacts.
	if err := svc.DeleteLocalSession(ctx, p.ID, sess.ID); err != nil {
		t.Fatalf("delete session: %v", err)
	}
	list, _ = svc.ListLocalSessions(ctx, p.ID)
	if len(list) != 0 {
		t.Fatalf("expected 0 sessions after manual delete, got %d", len(list))
	}
}

func TestSessionOrganizationRetentionSearchForkAndPresets(t *testing.T) {
	svc := newTestSvc(t, http.DefaultClient)
	ctx := context.Background()

	now := time.Date(2026, 11, 25, 10, 0, 0, 0, time.UTC)
	svc.Now = func() time.Time { return now }

	p, err := svc.Save(ctx, Spec{
		Name:         "DevOps",
		BaseURL:      "http://127.0.0.1:8642",
		APIKey:       "key-devops-123",
		AllowPrivate: true,
	})
	if err != nil {
		t.Fatalf("save profile: %v", err)
	}

	// Create an old unpinned session (120 days ago) and an old pinned session (120 days ago).
	svc.Now = func() time.Time { return now.Add(-120 * 24 * time.Hour) }
	oldUnpinned, err := svc.CreateLocalSession(ctx, p.ID, "Old Stale Deploy", "", "nyxholm", "", "")
	if err != nil {
		t.Fatalf("create oldUnpinned: %v", err)
	}
	oldPinned, err := svc.CreateLocalSession(ctx, p.ID, "Pinned Runbook", "", "nyxholm", "", "")
	if err != nil {
		t.Fatalf("create oldPinned: %v", err)
	}
	pinnedTrue := true
	tags := []string{"prod", "#Infra", "prod"}
	if _, err := svc.UpdateLocalSessionPatch(ctx, p.ID, oldPinned.ID, LocalSessionPatch{
		Pinned: &pinnedTrue,
		Tags:   &tags,
	}); err != nil {
		t.Fatalf("pin session: %v", err)
	}

	// Fresh session today with messages & artifact.
	svc.Now = func() time.Time { return now }
	fresh, err := svc.CreateLocalSession(ctx, p.ID, "Active Incident", "", "nyxholm", "", "")
	if err != nil {
		t.Fatalf("create fresh: %v", err)
	}
	if _, err := svc.SaveLocalMessage(ctx, p.ID, fresh.ID, StoredMessage{ID: "m1", Role: "user", Content: "Cek error postgresql connection pool"}); err != nil {
		t.Fatalf("save m1: %v", err)
	}
	if _, err := svc.SaveLocalMessage(ctx, p.ID, fresh.ID, StoredMessage{ID: "m2", Role: "assistant", Content: "Coba naikkan max_connections"}); err != nil {
		t.Fatalf("save m2: %v", err)
	}
	if _, err := svc.SaveLocalMessage(ctx, p.ID, fresh.ID, StoredMessage{ID: "m3", Role: "user", Content: "Lanjut langkah ketiga"}); err != nil {
		t.Fatalf("save m3: %v", err)
	}
	if _, err := svc.SaveArtifact(ctx, p.ID, fresh.ID, Artifact{
		MessageID: "m2", Identifier: "pg-tuning", Title: "PostgreSQL Tuning Guide", Kind: "markdown", Content: "shared_buffers = 4GB",
	}); err != nil {
		t.Fatalf("save artifact: %v", err)
	}

	// Cross-session search finds tags, messages, and artifacts.
	hits, err := svc.SearchLocalSessions(ctx, p.ID, "shared_buffers")
	if err != nil || len(hits) != 1 || hits[0].SessionID != fresh.ID || hits[0].MatchKind != "artifact" {
		t.Fatalf("artifact search failed: %+v, %v", hits, err)
	}
	hits, err = svc.SearchLocalSessions(ctx, p.ID, "infra")
	if err != nil || len(hits) != 1 || hits[0].SessionID != oldPinned.ID {
		t.Fatalf("tag search failed: %+v, %v", hits, err)
	}
	hits, err = svc.SearchLocalSessions(ctx, p.ID, "connection pool")
	if err != nil || len(hits) != 1 || hits[0].MatchKind != "message" {
		t.Fatalf("message search failed: %+v, %v", hits, err)
	}

	// Fork up to m2 copies 2 messages and the linked artifact.
	branch, err := svc.ForkLocalSession(ctx, p.ID, fresh.ID, "m2", "Incident Branch")
	if err != nil {
		t.Fatalf("fork: %v", err)
	}
	bMsgs, _ := svc.ListLocalMessages(ctx, p.ID, branch.ID)
	bArts, _ := svc.ListArtifacts(ctx, p.ID, branch.ID)
	if len(bMsgs) != 2 || len(bArts) != 1 || branch.Title != "Incident Branch" {
		t.Fatalf("unexpected branch: %+v msgs=%d arts=%d", branch, len(bMsgs), len(bArts))
	}

	// Truncate strictly after m1 removes m2 and m3.
	if err := svc.TruncateLocalMessages(ctx, p.ID, fresh.ID, "m1", false); err != nil {
		t.Fatalf("truncate: %v", err)
	}
	afterTrunc, _ := svc.ListLocalMessages(ctx, p.ID, fresh.ID)
	if len(afterTrunc) != 1 || afterTrunc[0].ID != "m1" {
		t.Fatalf("expected 1 message after truncate, got %+v", afterTrunc)
	}

	// Retention policy & stale cleanup: deletes oldUnpinned, ALWAYS preserves oldPinned & fresh!
	if days, err := svc.GetRetentionDays(ctx); err != nil || days != DefaultRetentionDays {
		t.Fatalf("default retention: %d, %v", days, err)
	}
	if err := svc.SetRetentionDays(ctx, 90); err != nil {
		t.Fatalf("set retention: %v", err)
	}
	staleCount, err := svc.CountStaleSessions(ctx, 90)
	if err != nil || staleCount != 1 {
		t.Fatalf("expected 1 stale unpinned session, got %d (%v)", staleCount, err)
	}
	deleted, err := svc.PruneConfiguredStaleSessions(ctx)
	if err != nil || deleted != 1 {
		t.Fatalf("expected 1 deleted stale session, got %d (%v)", deleted, err)
	}
	if _, err := svc.GetLocalSession(ctx, p.ID, oldUnpinned.ID); !errors.Is(err, ErrNotFound) {
		t.Fatalf("old unpinned session should have been pruned, err=%v", err)
	}
	if _, err := svc.GetLocalSession(ctx, p.ID, oldPinned.ID); err != nil {
		t.Fatalf("old pinned session MUST be protected from prune: %v", err)
	}

	// Pinned sessions appear first in ListLocalSessions.
	listed, err := svc.ListLocalSessions(ctx, p.ID)
	if err != nil || len(listed) < 2 || listed[0].ID != oldPinned.ID || !listed[0].Pinned {
		t.Fatalf("expected pinned session first: %+v, %v", listed, err)
	}

	// Per-profile prompt presets CRUD.
	pr, err := svc.SavePreset(ctx, p.ID, "Postmortem", "Buatkan laporan postmortem lengkap dalam tabel.")
	if err != nil || pr.ID == "" {
		t.Fatalf("save preset: %+v, %v", pr, err)
	}
	presets, err := svc.ListPresets(ctx, p.ID)
	if err != nil || len(presets) != 1 || presets[0].Title != "Postmortem" {
		t.Fatalf("list presets: %+v, %v", presets, err)
	}
	if err := svc.DeletePreset(ctx, p.ID, pr.ID); err != nil {
		t.Fatalf("delete preset: %v", err)
	}
	presets, _ = svc.ListPresets(ctx, p.ID)
	if len(presets) != 0 {
		t.Fatalf("expected 0 presets after delete, got %d", len(presets))
	}
}

func TestAllProfilesGroupAndDisplayRename(t *testing.T) {
	ctx := context.Background()
	svc := newTestSvc(t, http.DefaultClient)

	p1, err := svc.Save(ctx, Spec{
		Name: "Coder", Slug: "hermes-coder", BaseURL: "http://127.0.0.1:8642",
		APIKey: "secret-1", AllowPrivate: true, Color: "sky",
	})
	if err != nil {
		t.Fatal(err)
	}
	p2, err := svc.Save(ctx, Spec{
		Name: "Research", Slug: "hermes-research", BaseURL: "http://127.0.0.1:8642",
		APIKey: "secret-2", AllowPrivate: true, Color: "teal",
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

	// Default group automatically includes ALL profiles and defaults orchestrator to the default profile (p1).
	grp, err := svc.GetAllGroup(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if grp.ID != AllProfilesGroupID || len(grp.MemberIDs) != 2 || grp.OrchestratorProfileID != p1.ID || !grp.AutoDiscuss || grp.MaxDiscussionTurns != 6 {
		t.Fatalf("unexpected default group: %+v", grp)
	}

	// Custom group display rename persists and still includes all profiles.
	newName, newDesc, newColor := "Tim AI Nyxholm", "Semua agen Hermes aktif", "pink"
	grp2, err := svc.UpdateAllGroup(ctx, GroupUpdate{Name: &newName, Description: &newDesc, Color: &newColor})
	if err != nil {
		t.Fatal(err)
	}
	if grp2.Name != "Tim AI Nyxholm" || grp2.Description != "Semua agen Hermes aktif" || grp2.Color != "pink" || len(grp2.MemberIDs) != 2 || grp2.OrchestratorProfileID != p1.ID {
		t.Fatalf("unexpected renamed group: %+v", grp2)
	}

	// Partial update changes orchestrator & maxDiscussionTurns while preserving custom display name.
	maxTurns := 8
	grp3, err := svc.UpdateAllGroup(ctx, GroupUpdate{OrchestratorProfileID: &p2.ID, MaxDiscussionTurns: &maxTurns})
	if err != nil {
		t.Fatal(err)
	}
	if grp3.Name != "Tim AI Nyxholm" || grp3.OrchestratorProfileID != p2.ID || grp3.MaxDiscussionTurns != 8 {
		t.Fatalf("unexpected orchestrator update: %+v", grp3)
	}

	// Group sessions, messages, artifacts, and search work under AllProfilesGroupID.
	gs, err := svc.CreateLocalSession(ctx, AllProfilesGroupID, "Diskusi Arsitektur", "", "nyxholm", "", "")
	if err != nil {
		t.Fatalf("create group session: %v", err)
	}
	if _, err := svc.SaveLocalMessage(ctx, AllProfilesGroupID, gs.ID, StoredMessage{
		ID:      "gm1",
		Role:    "assistant",
		Content: "Rekomendasi dari Dev Utama",
		Runtime: json.RawMessage(`{"profileId":"` + p1.ID + `","profileName":"Dev Utama (Preview)","profileColor":"violet"}`),
	}); err != nil {
		t.Fatalf("save group message: %v", err)
	}
	art, err := svc.SaveArtifact(ctx, AllProfilesGroupID, gs.ID, Artifact{
		Identifier: "arch-plan", Title: "Architecture Plan", Kind: "markdown", Content: "# Plan\n- Step 1",
	})
	if err != nil || art.Version != 1 {
		t.Fatalf("save group artifact: %+v err=%v", art, err)
	}
	hits, err := svc.SearchLocalSessions(ctx, AllProfilesGroupID, "Arsitektur")
	if err != nil || len(hits) != 1 || hits[0].SessionID != gs.ID {
		t.Fatalf("search group sessions: %+v err=%v", hits, err)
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

func TestProvisionHermesProfileKeepsConversationAndVerifiesExpectedModel(t *testing.T) {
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
	session, err := svc.CreateLocalSession(ctx, original.ID, "Persisted chat", "", "web", "", "")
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
	if _, err := svc.GetLocalSession(ctx, original.ID, session.ID); err != nil {
		t.Fatalf("original chat was lost: %v", err)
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
