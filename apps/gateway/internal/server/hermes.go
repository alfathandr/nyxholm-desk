package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/middleware"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

const hermesMaxBody = 24 << 20

// HermesHandler serves /v1/hermes/*: multi-profile management, allowlisted Hermes Agent API proxy,
// model options discovery, and streaming chat with multimodal image support.
// Session auth is applied by the caller; step-up protects creating, modifying, deleting, or testing unsaved profiles.
func (f *Features) HermesHandler() http.Handler {
	chatLimit := middleware.NewLimiter(1, 24)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rest := strings.TrimPrefix(r.URL.Path, "/v1/hermes/")
		ctx := r.Context()

		stepUp := func() bool {
			if err := f.Auth.RequireOperationStepUp(ctx, r); err != nil {
				problem.Write(w, r, http.StatusForbidden, problem.CodeStepUpRequired, "Step-up verification required")
				return false
			}
			return true
		}
		bad := func() { problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Bad Request") }
		fail := func(err error) {
			var ue *hermesx.UpstreamError
			switch {
			case errors.As(err, &ue):
				if ue.Status == http.StatusUnauthorized || ue.Status == http.StatusForbidden {
					problem.Write(w, r, http.StatusBadRequest, "hermes_key_rejected", ue.Body)
					return
				}
				if ue.Status == http.StatusConflict {
					problem.Write(w, r, http.StatusConflict, "hermes_conflict", ue.Body)
					return
				}
				if ue.Status == http.StatusTooManyRequests {
					problem.Write(w, r, http.StatusTooManyRequests, "hermes_rate_limited", ue.Body)
					return
				}
				if ue.Status == http.StatusGatewayTimeout {
					problem.Write(w, r, http.StatusGatewayTimeout, "upstream_timeout", ue.Body)
					return
				}
				if ue.Status >= 400 && ue.Status < 500 {
					problem.Write(w, r, ue.Status, "hermes_bad_request", ue.Body)
					return
				}
				problem.Write(w, r, http.StatusBadGateway, "upstream_failed", ue.Body)
			case errors.Is(err, hermesx.ErrNotFound):
				problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Hermes profile not found")
			case errors.Is(err, hermesx.ErrSessionRunning):
				problem.Write(w, r, http.StatusConflict, "hermes_conflict", "A Hermes session is already running")
			case errors.Is(err, hermesx.ErrBadConfig):
				bad()
			case errors.Is(err, hermesx.ErrRejected):
				problem.Write(w, r, http.StatusBadRequest, "hermes_key_rejected", "Hermes Agent rejected the API key")
			case errors.Is(err, hermesx.ErrNotAllowed):
				problem.Write(w, r, http.StatusForbidden, problem.CodeForbidden, "Forbidden")
			case errors.Is(err, hermesx.ErrUpstream):
				problem.Write(w, r, http.StatusBadGateway, "upstream_failed", "Hermes Agent is unavailable")
			default:
				problem.Write(w, r, http.StatusInternalServerError, "internal", "Internal Server Error")
			}
		}

		// POST /v1/hermes/test — probe unsaved profile credentials before saving (step-up gated).
		if rest == "test" && r.Method == http.MethodPost {
			if !stepUp() {
				return
			}
			var in struct {
				BaseURL      string `json:"baseUrl"`
				Slug         string `json:"slug"`
				APIKey       string `json:"apiKey"`
				AllowPrivate bool   `json:"allowPrivate"`
			}
			if json.NewDecoder(io.LimitReader(r.Body, 16<<10)).Decode(&in) != nil {
				bad()
				return
			}
			res, err := f.Hermes.TestRaw(ctx, in.BaseURL, in.Slug, in.APIKey, in.AllowPrivate)
			if err != nil {
				fail(err)
				return
			}
			writeJSON(w, http.StatusOK, res)
			return
		}

		// GET/POST /v1/hermes/profiles
		if rest == "profiles" {
			switch r.Method {
			case http.MethodGet:
				items, err := f.Hermes.List(ctx)
				if err != nil {
					fail(err)
					return
				}
				writeJSON(w, http.StatusOK, map[string]any{"items": items})
			case http.MethodPost:
				if !stepUp() {
					return
				}
				var sp hermesx.Spec
				if json.NewDecoder(io.LimitReader(r.Body, 64<<10)).Decode(&sp) != nil {
					bad()
					return
				}
				sp.ID = ""
				p, err := f.Hermes.Save(ctx, sp)
				if err != nil {
					f.record(ctx, "hermes.profile.save", "failure", nil)
					fail(err)
					return
				}
				f.record(ctx, "hermes.profile.save", "success", map[string]string{"name": p.Name, "slug": p.Slug})
				writeJSON(w, http.StatusOK, p)
			default:
				problem.MethodNotAllowed(w, r, "GET, POST")
			}
			return
		}

		if rest == "settings/defaults" {
			var defaults hermesx.RuntimeDefaults
			var err error
			switch r.Method {
			case http.MethodGet:
				defaults, err = f.Hermes.GetRuntimeDefaults(ctx)
			case http.MethodPatch:
				if json.NewDecoder(io.LimitReader(r.Body, 4<<10)).Decode(&defaults) != nil {
					bad()
					return
				}
				defaults, err = f.Hermes.SetRuntimeDefaults(ctx, defaults)
				if err == nil {
					f.record(ctx, "hermes.settings.defaults.save", "success", nil)
				}
			default:
				problem.MethodNotAllowed(w, r, "GET, PATCH")
				return
			}
			if err != nil {
				fail(err)
				return
			}
			w.Header().Set("Cache-Control", "private, no-store")
			writeJSON(w, http.StatusOK, defaults)
			return
		}

		// GET/PATCH /v1/hermes/settings — stale-session retention policy (pinned sessions are always protected).
		if rest == "settings" {
			switch r.Method {
			case http.MethodGet:
				days, err := f.Hermes.GetRetentionDays(ctx)
				if err != nil {
					fail(err)
					return
				}
				stale, _ := f.Hermes.CountStaleSessions(ctx, days)
				writeJSON(w, http.StatusOK, map[string]any{"retentionDays": days, "staleCount": stale})
			case http.MethodPatch:
				var in struct {
					RetentionDays int `json:"retentionDays"`
				}
				if json.NewDecoder(io.LimitReader(r.Body, 4<<10)).Decode(&in) != nil {
					bad()
					return
				}
				if err := f.Hermes.SetRetentionDays(ctx, in.RetentionDays); err != nil {
					fail(err)
					return
				}
				stale, _ := f.Hermes.CountStaleSessions(ctx, in.RetentionDays)
				f.record(ctx, "hermes.settings.save", "success", nil)
				writeJSON(w, http.StatusOK, map[string]any{"retentionDays": in.RetentionDays, "staleCount": stale})
			default:
				problem.MethodNotAllowed(w, r, "GET, PATCH")
			}
			return
		}

		// POST /v1/hermes/sessions/prune — clean stale unpinned sessions now.
		if rest == "sessions/prune" && r.Method == http.MethodPost {
			var in struct {
				Days *int `json:"days"`
			}
			_ = json.NewDecoder(io.LimitReader(r.Body, 4<<10)).Decode(&in)
			days, err := f.Hermes.GetRetentionDays(ctx)
			if err != nil {
				fail(err)
				return
			}
			if in.Days != nil {
				if *in.Days < 1 || *in.Days > 3650 {
					bad()
					return
				}
				days = *in.Days
			}
			deleted, err := f.Hermes.PruneStaleSessions(ctx, days)
			if err != nil {
				fail(err)
				return
			}
			stale, _ := f.Hermes.CountStaleSessions(ctx, days)
			f.record(ctx, "hermes.sessions.prune", "success", nil)
			writeJSON(w, http.StatusOK, map[string]any{"deleted": deleted, "staleCount": stale})
			return
		}

		// GET/PATCH /v1/hermes/group — Nyxholm-only display settings for the All-Profiles Hermes Group.
		if rest == "group" {
			switch r.Method {
			case http.MethodGet:
				g, err := f.Hermes.GetAllGroup(ctx)
				if err != nil {
					fail(err)
					return
				}
				writeJSON(w, http.StatusOK, g)
			case http.MethodPatch:
				var in hermesx.GroupUpdate
				if json.NewDecoder(io.LimitReader(r.Body, 16<<10)).Decode(&in) != nil {
					bad()
					return
				}
				g, err := f.Hermes.UpdateAllGroup(ctx, in)
				if err != nil {
					fail(err)
					return
				}
				f.record(ctx, "hermes.group.update", "success", map[string]string{"name": g.Name, "orchestrator": g.OrchestratorProfileID})
				writeJSON(w, http.StatusOK, g)
			default:
				problem.MethodNotAllowed(w, r, "GET, PATCH")
			}
			return
		}

		// GET /v1/hermes/runs/active — lightweight in-memory list of all active Hermes runs across profiles & group.
		if rest == "runs/active" {
			if r.Method != http.MethodGet {
				problem.MethodNotAllowed(w, r, "GET")
				return
			}
			w.Header().Set("Cache-Control", "private, no-store")
			writeJSON(w, http.StatusOK, map[string]any{"items": f.Hermes.ActiveSessionRuns()})
			return
		}

		// /v1/hermes/profiles/{id}[/...]
		if !strings.HasPrefix(rest, "profiles/") {
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
			return
		}
		tail := strings.TrimPrefix(rest, "profiles/")
		id, sub, hasSub := strings.Cut(tail, "/")
		if id == "" || strings.ContainsAny(id, "/\\..") {
			bad()
			return
		}

		if !hasSub {
			switch r.Method {
			case http.MethodGet:
				p, err := f.Hermes.Get(ctx, id)
				if err != nil {
					fail(err)
					return
				}
				writeJSON(w, http.StatusOK, p)
			case http.MethodPut:
				if !stepUp() {
					return
				}
				var sp hermesx.Spec
				if json.NewDecoder(io.LimitReader(r.Body, 64<<10)).Decode(&sp) != nil {
					bad()
					return
				}
				sp.ID = id
				p, err := f.Hermes.Save(ctx, sp)
				if err != nil {
					f.record(ctx, "hermes.profile.save", "failure", nil)
					fail(err)
					return
				}
				f.record(ctx, "hermes.profile.save", "success", map[string]string{"name": p.Name, "slug": p.Slug})
				writeJSON(w, http.StatusOK, p)
			case http.MethodDelete:
				if !stepUp() {
					return
				}
				if err := f.Hermes.Delete(ctx, id); err != nil {
					fail(err)
					return
				}
				f.record(ctx, "hermes.profile.delete", "success", map[string]string{"id": id})
				w.WriteHeader(http.StatusNoContent)
			default:
				problem.MethodNotAllowed(w, r, "GET, PUT, DELETE")
			}
			return
		}

		switch {
		case sub == "display" && r.Method == http.MethodPatch:
			var in struct {
				Name        string `json:"name"`
				Description string `json:"description"`
				Color       string `json:"color"`
			}
			if json.NewDecoder(io.LimitReader(r.Body, 16<<10)).Decode(&in) != nil {
				bad()
				return
			}
			p, err := f.Hermes.UpdateProfileDisplay(ctx, id, in.Name, in.Description, in.Color)
			if err != nil {
				fail(err)
				return
			}
			f.record(ctx, "hermes.profile.rename", "success", map[string]string{"id": id, "name": p.Name})
			writeJSON(w, http.StatusOK, p)

		case sub == "defaults" && r.Method == http.MethodPatch:
			var in struct {
				DefaultProvider string `json:"defaultProvider"`
				DefaultModel    string `json:"defaultModel"`
				ReasoningEffort string `json:"reasoningEffort"`
				ServiceTier     string `json:"serviceTier"`
				SystemPrompt    string `json:"systemPrompt"`
			}
			if json.NewDecoder(io.LimitReader(r.Body, 64<<10)).Decode(&in) != nil {
				bad()
				return
			}
			p, err := f.Hermes.UpdateDefaults(ctx, id, in.DefaultProvider, in.DefaultModel, in.ReasoningEffort, in.ServiceTier, in.SystemPrompt)
			if err != nil {
				fail(err)
				return
			}
			writeJSON(w, http.StatusOK, p)

		case sub == "modules" && r.Method == http.MethodPatch:
			var in struct {
				Modules []string `json:"modules"`
			}
			if json.NewDecoder(io.LimitReader(r.Body, 16<<10)).Decode(&in) != nil {
				bad()
				return
			}
			p, err := f.Hermes.UpdateModules(ctx, id, in.Modules)
			if err != nil {
				fail(err)
				return
			}
			f.record(ctx, "hermes.profile.modules", "success", map[string]string{"id": id, "modules": strings.Join(p.Modules, ",")})
			writeJSON(w, http.StatusOK, p)

		case sub == "module-actions" && r.Method == http.MethodPost:
			var in hermesx.ModuleActionRequest
			if json.NewDecoder(io.LimitReader(r.Body, 64<<10)).Decode(&in) != nil {
				bad()
				return
			}
			actCtx := hermesx.WithModuleCallerAuth(ctx, hermesx.ModuleCallerAuth{
				Authorization: r.Header.Get("Authorization"),
				CfAccessJWT:   r.Header.Get("Cf-Access-Jwt-Assertion"),
				StepUpToken:   f.Auth.IssueTrustedStepUp(ctx, r),
			})
			res, err := f.Hermes.ExecuteModuleAction(actCtx, id, in)
			if err != nil {
				fail(err)
				return
			}
			writeJSON(w, http.StatusOK, res)

		case sub == "test" && r.Method == http.MethodPost:
			res, err := f.Hermes.Test(ctx, id)
			if err != nil {
				fail(err)
				return
			}
			writeJSON(w, http.StatusOK, res)

		case sub == "models" && r.Method == http.MethodGet:
			refresh := r.URL.Query().Get("refresh") == "1" || r.URL.Query().Get("refresh") == "true"
			code, out, err := f.Hermes.Models(ctx, id, refresh)
			if err != nil {
				fail(err)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("Cache-Control", "private, no-store")
			w.WriteHeader(code)
			_, _ = w.Write(out) // #nosec G705 -- JSON MIME type is pinned above; gateway middleware sets nosniff.

		case (sub == "chat" || sub == "chat/stream") && r.Method == http.MethodPost:
			principal, _ := auth.PrincipalFrom(ctx)
			if principal.Session == nil {
				problem.Write(w, r, http.StatusUnauthorized, problem.CodeUnauthenticated, "Authentication required")
				return
			}
			if ok, _, retry := chatLimit.Allow(principal.Session.ID); !ok {
				w.Header().Set("Retry-After", strconv.Itoa(int(retry/time.Second)+1))
				problem.Write(w, r, http.StatusTooManyRequests, "hermes_rate_limited", "Too many Hermes chat requests")
				return
			}
			defer func() { _ = r.Body.Close() }()
			body, err := io.ReadAll(io.LimitReader(r.Body, hermesMaxBody+1))
			if err != nil || len(body) > hermesMaxBody {
				problem.Write(w, r, http.StatusRequestEntityTooLarge, problem.CodeTooLarge, "Payload too large")
				return
			}
			var in hermesx.ChatStreamRequest
			if json.Unmarshal(body, &in) != nil || len(in.Messages) == 0 {
				bad()
				return
			}
			auditDetail := map[string]string{"profile": id}
			if sub == "chat" {
				out, err := f.Hermes.CompleteChat(ctx, id, in)
				if err != nil {
					f.record(ctx, "hermes.chat", "failure", auditDetail)
					fail(err)
					return
				}
				w.Header().Set("Cache-Control", "no-store")
				writeJSON(w, http.StatusOK, out)
			} else if err := f.Hermes.StreamChat(ctx, id, in, w); err != nil {
				f.record(ctx, "hermes.chat", "failure", auditDetail)
				fail(err)
				return
			}
			f.record(ctx, "hermes.chat", "success", auditDetail)

		case sub == "search" && r.Method == http.MethodGet:
			q := r.URL.Query().Get("q")
			hits, err := f.Hermes.SearchLocalSessions(ctx, id, q)
			if err != nil {
				fail(err)
				return
			}
			writeJSON(w, http.StatusOK, map[string]any{"items": hits})

		case sub == "presets":
			switch r.Method {
			case http.MethodGet:
				items, err := f.Hermes.ListPresets(ctx, id)
				if err != nil {
					fail(err)
					return
				}
				writeJSON(w, http.StatusOK, map[string]any{"items": items})
			case http.MethodPost:
				var in struct {
					Title  string `json:"title"`
					Prompt string `json:"prompt"`
				}
				if json.NewDecoder(io.LimitReader(r.Body, 32<<10)).Decode(&in) != nil {
					bad()
					return
				}
				p, err := f.Hermes.SavePreset(ctx, id, in.Title, in.Prompt)
				if err != nil {
					fail(err)
					return
				}
				writeJSON(w, http.StatusOK, p)
			default:
				problem.MethodNotAllowed(w, r, "GET, POST")
			}

		case strings.HasPrefix(sub, "presets/") && r.Method == http.MethodDelete:
			pid := strings.TrimPrefix(sub, "presets/")
			if pid == "" || strings.ContainsAny(pid, "/\\..") {
				bad()
				return
			}
			if err := f.Hermes.DeletePreset(ctx, id, pid); err != nil {
				fail(err)
				return
			}
			w.WriteHeader(http.StatusNoContent)

		case sub == "sessions":
			switch r.Method {
			case http.MethodGet:
				items, err := f.Hermes.ListLocalSessions(ctx, id)
				if err != nil {
					fail(err)
					return
				}
				writeJSON(w, http.StatusOK, map[string]any{"items": items})
			case http.MethodPost:
				var in struct {
					Title           string `json:"title"`
					HermesSessionID string `json:"hermesSessionId"`
					Source          string `json:"source"`
					Model           string `json:"model"`
					Provider        string `json:"provider"`
				}
				if json.NewDecoder(io.LimitReader(r.Body, 32<<10)).Decode(&in) != nil {
					bad()
					return
				}
				sess, err := f.Hermes.CreateLocalSession(ctx, id, in.Title, in.HermesSessionID, in.Source, in.Model, in.Provider)
				if err != nil {
					fail(err)
					return
				}
				writeJSON(w, http.StatusOK, sess)
			default:
				problem.MethodNotAllowed(w, r, "GET, POST")
			}

		case strings.HasPrefix(sub, "sessions/"):
			stail := strings.TrimPrefix(sub, "sessions/")
			sid, ssub, hasSsub := strings.Cut(stail, "/")
			if sid == "" || strings.ContainsAny(sid, "/\\..") {
				bad()
				return
			}
			if !hasSsub {
				switch r.Method {
				case http.MethodGet:
					sess, err := f.Hermes.GetLocalSession(ctx, id, sid)
					if err != nil {
						fail(err)
						return
					}
					writeJSON(w, http.StatusOK, sess)
				case http.MethodPatch:
					var patch hermesx.LocalSessionPatch
					if json.NewDecoder(io.LimitReader(r.Body, 32<<10)).Decode(&patch) != nil {
						bad()
						return
					}
					sess, err := f.Hermes.UpdateLocalSessionPatch(ctx, id, sid, patch)
					if err != nil {
						fail(err)
						return
					}
					writeJSON(w, http.StatusOK, sess)
				case http.MethodDelete:
					if err := f.Hermes.DeleteLocalSession(ctx, id, sid); err != nil {
						fail(err)
						return
					}
					f.record(ctx, "hermes.session.delete", "success", map[string]string{"profile": id, "session": sid})
					w.WriteHeader(http.StatusNoContent)
				default:
					problem.MethodNotAllowed(w, r, "GET, PATCH, DELETE")
				}
				return
			}
			switch {
			case ssub == "run" && r.Method == http.MethodGet:
				w.Header().Set("Cache-Control", "no-store")
				if run := f.Hermes.SessionRun(id, sid); run != nil {
					writeJSON(w, http.StatusOK, run)
				} else {
					w.WriteHeader(http.StatusNoContent)
				}
			case ssub == "run" && r.Method == http.MethodPost:
				p, _ := auth.PrincipalFrom(ctx)
				if p.Session == nil {
					problem.Write(w, r, http.StatusUnauthorized, problem.CodeUnauthenticated, "Authentication required")
					return
				}
				if ok, _, retry := chatLimit.Allow(p.Session.ID); !ok {
					w.Header().Set("Retry-After", strconv.Itoa(int(retry/time.Second)+1))
					problem.Write(w, r, http.StatusTooManyRequests, "hermes_rate_limited", "Too many Hermes chat requests")
					return
				}
				const runMaxBody = 2 * hermesMaxBody
				body, err := io.ReadAll(io.LimitReader(r.Body, runMaxBody+1))
				if err != nil || len(body) > runMaxBody {
					problem.Write(w, r, http.StatusRequestEntityTooLarge, problem.CodeTooLarge, "Payload too large")
					return
				}
				var input hermesx.SessionRunInput
				if json.Unmarshal(body, &input) != nil {
					bad()
					return
				}
				runCtx := hermesx.WithModuleCallerAuth(ctx, hermesx.ModuleCallerAuth{
					Authorization: r.Header.Get("Authorization"),
					CfAccessJWT:   r.Header.Get("Cf-Access-Jwt-Assertion"),
					StepUpToken:   f.Auth.IssueTrustedStepUp(ctx, r),
				})
				run, err := f.Hermes.StartSessionRun(runCtx, id, sid, input)
				if err != nil {
					fail(err)
					return
				}
				f.record(ctx, "hermes.chat", "accepted", map[string]string{"profile": id, "session": sid, "run": run.ID})
				writeJSON(w, http.StatusAccepted, run)
			case strings.HasPrefix(ssub, "run/"):
				runID := strings.TrimPrefix(ssub, "run/")
				var err error
				switch r.Method {
				case http.MethodDelete:
					err = f.Hermes.StopSessionRun(id, sid, runID)
				case http.MethodPatch:
					var input hermesx.RunPromptAnswer
					if json.NewDecoder(io.LimitReader(r.Body, 32<<10)).Decode(&input) != nil {
						bad()
						return
					}
					err = f.Hermes.AnswerSessionRun(ctx, id, sid, runID, input)
				default:
					problem.MethodNotAllowed(w, r, "DELETE, PATCH")
					return
				}
				if err != nil {
					fail(err)
					return
				}
				w.WriteHeader(http.StatusNoContent)
			case ssub == "fork" && r.Method == http.MethodPost:
				var in struct {
					UpToMessageID string `json:"upToMessageId"`
					Title         string `json:"title"`
				}
				_ = json.NewDecoder(io.LimitReader(r.Body, 16<<10)).Decode(&in)
				forked, err := f.Hermes.ForkLocalSession(ctx, id, sid, in.UpToMessageID, in.Title)
				if err != nil {
					fail(err)
					return
				}
				writeJSON(w, http.StatusOK, forked)
			case ssub == "truncate" && r.Method == http.MethodPost:
				var in struct {
					FromMessageID string `json:"fromMessageId"`
					Inclusive     bool   `json:"inclusive"`
				}
				if json.NewDecoder(io.LimitReader(r.Body, 16<<10)).Decode(&in) != nil || strings.TrimSpace(in.FromMessageID) == "" {
					bad()
					return
				}
				if err := f.Hermes.TruncateLocalMessages(ctx, id, sid, in.FromMessageID, in.Inclusive); err != nil {
					fail(err)
					return
				}
				w.WriteHeader(http.StatusNoContent)
			case ssub == "messages" && r.Method == http.MethodGet:
				msgs, err := f.Hermes.ListLocalMessages(ctx, id, sid)
				if err != nil {
					fail(err)
					return
				}
				writeJSON(w, http.StatusOK, map[string]any{"items": msgs})
			case ssub == "messages" && r.Method == http.MethodPost:
				body, err := io.ReadAll(io.LimitReader(r.Body, hermesMaxBody+1))
				if err != nil || len(body) > hermesMaxBody {
					problem.Write(w, r, http.StatusRequestEntityTooLarge, problem.CodeTooLarge, "Payload too large")
					return
				}
				var msg hermesx.StoredMessage
				if json.Unmarshal(body, &msg) != nil {
					bad()
					return
				}
				saved, err := f.Hermes.SaveLocalMessage(ctx, id, sid, msg)
				if err != nil {
					fail(err)
					return
				}
				writeJSON(w, http.StatusOK, saved)
			case ssub == "artifacts" && r.Method == http.MethodGet:
				arts, err := f.Hermes.ListArtifacts(ctx, id, sid)
				if err != nil {
					fail(err)
					return
				}
				writeJSON(w, http.StatusOK, map[string]any{"items": arts})
			case ssub == "artifacts" && r.Method == http.MethodPost:
				body, err := io.ReadAll(io.LimitReader(r.Body, 4<<20+1))
				if err != nil || len(body) > 4<<20 {
					problem.Write(w, r, http.StatusRequestEntityTooLarge, problem.CodeTooLarge, "Payload too large")
					return
				}
				var art hermesx.Artifact
				if json.Unmarshal(body, &art) != nil {
					bad()
					return
				}
				saved, err := f.Hermes.SaveArtifact(ctx, id, sid, art)
				if err != nil {
					fail(err)
					return
				}
				writeJSON(w, http.StatusOK, saved)
			case strings.HasPrefix(ssub, "artifacts/") && r.Method == http.MethodDelete:
				aid := strings.TrimPrefix(ssub, "artifacts/")
				if aid == "" || strings.ContainsAny(aid, "/\\..") {
					bad()
					return
				}
				if err := f.Hermes.DeleteArtifact(ctx, id, sid, aid); err != nil {
					fail(err)
					return
				}
				w.WriteHeader(http.StatusNoContent)
			default:
				problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
			}

		case sub == "skills" && r.Method == http.MethodGet:
			out, err := f.Hermes.ListSkills(ctx, id)
			if err != nil {
				fail(err)
				return
			}
			w.Header().Set("Cache-Control", "private, no-store")
			writeJSON(w, http.StatusOK, json.RawMessage(out))

		case strings.HasPrefix(sub, "proxy/"):
			apiPath := "/" + strings.TrimPrefix(sub, "proxy/")
			body, err := io.ReadAll(io.LimitReader(r.Body, 4<<20+1))
			if err != nil || len(body) > 4<<20 {
				problem.Write(w, r, http.StatusRequestEntityTooLarge, problem.CodeTooLarge, "Payload too large")
				return
			}
			code, out, _, err := f.Hermes.Proxy(ctx, id, r.Method, apiPath, r.URL.RawQuery, body)
			if err != nil {
				fail(err)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("Cache-Control", "private, no-store")
			w.WriteHeader(code)
			_, _ = w.Write(out) // #nosec G705 -- JSON MIME type is pinned above; gateway middleware sets nosniff.

		default:
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		}
	})
}
