package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/ghx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

// GHHandler serves /v1/github/*: token management, the webhook secret and the allowlisted GitHub API proxy (GH-01…GH-05).
func (f *Features) GHHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rest := strings.TrimPrefix(r.URL.Path, "/v1/github/")
		ctx := r.Context()
		stepUp := func() bool {
			if err := f.Auth.RequireOperationStepUp(ctx, r); err != nil {
				problem.Write(w, r, http.StatusForbidden, problem.CodeStepUpRequired, "Step-up verification required")
				return false
			}
			return true
		}
		bad := func() { problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Bad Request") }
		switch {
		case rest == "tokens" && r.Method == http.MethodGet:
			items, err := f.GH.List(ctx)
			if err != nil {
				problem.Write(w, r, http.StatusInternalServerError, "internal", "Internal Server Error")
				return
			}
			writeJSON(w, http.StatusOK, map[string]any{"items": items})
		case rest == "tokens" && r.Method == http.MethodPost:
			if !stepUp() {
				return
			}
			var in struct{ Label, Token string }
			if json.NewDecoder(io.LimitReader(r.Body, 8<<10)).Decode(&in) != nil {
				bad()
				return
			}
			t, err := f.GH.Add(ctx, in.Label, in.Token)
			if err != nil {
				f.record(ctx, "github.connect", "failure", nil)
				if errors.Is(err, ghx.ErrBadToken) {
					problem.Write(w, r, http.StatusBadRequest, "github_token_rejected", "GitHub did not accept this token")
				} else {
					problem.Write(w, r, http.StatusBadGateway, "upstream_failed", "GitHub is unavailable")
				}
				return
			}
			f.record(ctx, "github.connect", "success", map[string]string{"login": t.Login})
			writeJSON(w, http.StatusOK, t)
		case strings.HasPrefix(rest, "tokens/") && r.Method == http.MethodDelete:
			if !stepUp() {
				return
			}
			if err := f.GH.Delete(ctx, strings.TrimPrefix(rest, "tokens/")); err != nil {
				problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
				return
			}
			f.record(ctx, "github.disconnect", "success", nil)
			w.WriteHeader(http.StatusNoContent)
		case rest == "webhook" && r.Method == http.MethodGet:
			if err := f.Auth.RequireStepUp(ctx, r); err != nil {
				problem.Write(w, r, http.StatusForbidden, problem.CodeStepUpRequired, "Step-up verification required")
				return
			}
			sec, err := f.GH.Secret(ctx)
			if err != nil {
				problem.Write(w, r, http.StatusInternalServerError, "internal", "Internal Server Error")
				return
			}
			writeJSON(w, http.StatusOK, map[string]string{"url": strings.TrimRight(f.webhookBase().String(), "/") + "/hooks/github", "secret": sec})
		case strings.HasPrefix(rest, "watch/") && r.Method == http.MethodGet:
			repos, err := f.GH.Watch(ctx, strings.TrimPrefix(rest, "watch/"))
			if err != nil {
				problem.NotFound(w, r)
				return
			}
			writeJSON(w, http.StatusOK, map[string]any{"repos": repos})
		case strings.HasPrefix(rest, "watch/") && r.Method == http.MethodPatch:
			var in struct {
				Repo    string `json:"repo"`
				Enabled *bool  `json:"enabled"`
			}
			if json.NewDecoder(io.LimitReader(r.Body, 4096)).Decode(&in) != nil || in.Enabled == nil {
				bad()
				return
			}
			err := f.GH.ToggleWatch(ctx, strings.TrimPrefix(rest, "watch/"), in.Repo, *in.Enabled)
			if errors.Is(err, ghx.ErrNotAllowed) {
				bad()
				return
			}
			if err != nil {
				problem.NotFound(w, r)
				return
			}
			w.WriteHeader(http.StatusNoContent)
		case strings.HasPrefix(rest, "watch/") && r.Method == http.MethodPut:
			var in struct {
				Repos []string `json:"repos"`
			}
			if json.NewDecoder(io.LimitReader(r.Body, 16<<10)).Decode(&in) != nil {
				bad()
				return
			}
			if err := f.GH.SetWatch(ctx, strings.TrimPrefix(rest, "watch/"), in.Repos); err != nil {
				problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
				return
			}
			w.WriteHeader(http.StatusNoContent)
		default:
			id, path, ok := strings.Cut(rest, "/api")
			if !ok || id == "" || strings.Contains(id, "/") || !strings.HasPrefix(path, "/") {
				problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
				return
			}
			if ghx.StepUp(r.Method, path) && !stepUp() {
				return
			}
			body, err := io.ReadAll(io.LimitReader(r.Body, 1<<20+1))
			if err != nil || len(body) > 1<<20 {
				problem.Write(w, r, http.StatusRequestEntityTooLarge, problem.CodeTooLarge, "Payload too large")
				return
			}
			code, out, ctype, err := f.GH.Proxy(ctx, id, r.Method, path, r.URL.RawQuery, body, r.Header.Get("Content-Type"))
			switch {
			case errors.Is(err, ghx.ErrNotAllowed):
				problem.Write(w, r, http.StatusForbidden, problem.CodeForbidden, "Forbidden")
				return
			case errors.Is(err, ghx.ErrNotFound):
				problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
				return
			case err != nil:
				problem.Write(w, r, http.StatusBadGateway, "upstream_failed", "GitHub is unavailable")
				return
			}
			if ghx.Mutating(r.Method) {
				outcome := "success"
				if code >= 400 {
					outcome = "failure"
				}
				f.record(ctx, "github.change", outcome, map[string]string{"method": r.Method, "path": path})
			}
			if !strings.HasPrefix(ctype, "application/json") && !strings.HasPrefix(ctype, "text/plain") {
				ctype = "application/octet-stream"
			}
			w.Header().Set("Content-Type", ctype)
			w.Header().Set("Cache-Control", "no-store")
			w.WriteHeader(code)
			_, _ = w.Write(out) // #nosec G705 -- JSON/plain data, content type pinned, nosniff set globally
		}
	})
}

// GHHook is POST /hooks/github (HMAC verified, GH-05).
func (f *Features) GHHook() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer func() { _ = r.Body.Close() }()
		b, err := io.ReadAll(io.LimitReader(r.Body, 5<<20))
		if err != nil {
			problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Bad Request")
			return
		}
		if f.GH.Verify(r.Context(), b, r.Header.Get("X-Hub-Signature-256")) != nil {
			problem.Write(w, r, http.StatusUnauthorized, problem.CodeUnauthenticated, "Unauthorized")
			return
		}
		f.GH.Ingest(r.Context(), r.Header.Get("X-GitHub-Event"), b, f.Notif)
		w.WriteHeader(http.StatusNoContent)
	})
}
