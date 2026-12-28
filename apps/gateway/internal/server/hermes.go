package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

// HermesHandler serves /v1/hermes/*: profile management, connection tests, shared
// model defaults and model discovery. Chat goes through /v1/trading/chat/stream only.
// routeRules limits it to the admin.
func (f *Features) HermesHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rest := strings.TrimPrefix(r.URL.Path, "/v1/hermes/")
		ctx := r.Context()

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
			case errors.Is(err, hermesx.ErrBadConfig):
				bad()
			case errors.Is(err, hermesx.ErrRejected):
				problem.Write(w, r, http.StatusBadRequest, "hermes_key_rejected", "Hermes Agent rejected the API key")
			case errors.Is(err, hermesx.ErrUpstream):
				problem.Write(w, r, http.StatusBadGateway, "upstream_failed", "Hermes Agent is unavailable")
			default:
				problem.Write(w, r, http.StatusInternalServerError, "internal", "Internal Server Error")
			}
		}

		// POST /v1/hermes/test — probe unsaved profile credentials before saving.
		if rest == "test" && r.Method == http.MethodPost {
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

		// GET /v1/hermes/chat/context — summary of active Hermes profile, OpenWA status, and all Exness accounts.
		if rest == "chat/context" {
			if r.Method != http.MethodGet {
				problem.MethodNotAllowed(w, r, "GET")
				return
			}
			f.handleHermesChatContext(w, r)
			return
		}

		// POST /v1/hermes/chat/stream — full-app Hermes master control chat with action execution.
		if rest == "chat/stream" {
			if r.Method != http.MethodPost {
				problem.MethodNotAllowed(w, r, "POST")
				return
			}
			f.handleHermesChatStream(w, r)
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
				if err := f.Hermes.Delete(ctx, id); err != nil {
					fail(err)
					return
				}
				if err := tradingx.ForgetHermesProfile(ctx, f.St.DB, id); err != nil {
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

		default:
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		}
	})
}
