package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strconv"
	"strings"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/aiquota"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

// AIQuotaHandler serves /v1/ai-quotas/*: multi-account AI subscription quota connections
// (Claude, OpenAI Codex, Antigravity, OpenCode Go), OAuth PKCE flows, manual refresh, and history.
// Session auth is applied by the caller; mutating credential operations require step-up verification.
func (f *Features) AIQuotaHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rest := strings.TrimPrefix(r.URL.Path, "/v1/ai-quotas/")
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
			var rle *aiquota.RateLimitError
			var authErr *aiquota.AuthError
			switch {
			case errors.As(err, &rle):
				problem.Write(w, r, http.StatusTooManyRequests, "aiquota_rate_limited", rle.Error())
			case errors.Is(err, aiquota.ErrInvalid):
				bad()
			case errors.Is(err, aiquota.ErrNotFound):
				problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Account not found")
			case errors.Is(err, aiquota.ErrOAuthState):
				problem.Write(w, r, http.StatusBadRequest, "aiquota_oauth_expired", "OAuth session expired or invalid")
			case errors.As(err, &authErr):
				problem.Write(w, r, http.StatusBadRequest, "aiquota_auth_failed", authErr.Error())
			case errors.Is(err, aiquota.ErrAuth):
				problem.Write(w, r, http.StatusBadRequest, "aiquota_auth_failed", "Provider rejected the credentials")
			case errors.Is(err, aiquota.ErrUpstream):
				problem.Write(w, r, http.StatusBadGateway, "upstream_failed", "Provider API unavailable")
			default:
				problem.Write(w, r, http.StatusInternalServerError, "internal", "Internal Server Error")
			}
		}

		switch {
		case rest == "accounts" && r.Method == http.MethodGet:
			items, err := f.AIQuota.List(ctx)
			if err != nil {
				fail(err)
				return
			}
			writeJSON(w, http.StatusOK, map[string]any{"items": items})

		case rest == "accounts" && r.Method == http.MethodPost:
			if !stepUp() {
				return
			}
			var sp aiquota.Spec
			if json.NewDecoder(io.LimitReader(r.Body, 64<<10)).Decode(&sp) != nil {
				bad()
				return
			}
			sp.ID = ""
			acct, err := f.AIQuota.Save(ctx, sp)
			if err != nil {
				f.record(ctx, "aiquota.save", "failure", map[string]string{"provider": sp.Provider})
				fail(err)
				return
			}
			f.record(ctx, "aiquota.save", "success", map[string]string{"provider": acct.Provider, "id": acct.ID})
			writeJSON(w, http.StatusOK, acct)

		case rest == "order" && r.Method == http.MethodPut:
			var in struct {
				IDs []string `json:"ids"`
			}
			if json.NewDecoder(io.LimitReader(r.Body, 16<<10)).Decode(&in) != nil {
				bad()
				return
			}
			if err := f.AIQuota.Reorder(ctx, in.IDs); err != nil {
				fail(err)
				return
			}
			w.WriteHeader(http.StatusNoContent)

		case rest == "refresh" && r.Method == http.MethodPost:
			force := r.URL.Query().Get("force") == "1"
			items, err := f.AIQuota.RefreshAll(ctx, force, f.Notif)
			if err != nil {
				fail(err)
				return
			}
			writeJSON(w, http.StatusOK, map[string]any{"items": items})

		case rest == "test" && r.Method == http.MethodPost:
			if !stepUp() {
				return
			}
			var sp aiquota.Spec
			if json.NewDecoder(io.LimitReader(r.Body, 64<<10)).Decode(&sp) != nil {
				bad()
				return
			}
			res, err := f.AIQuota.TestRaw(ctx, sp)
			if err != nil {
				fail(err)
				return
			}
			writeJSON(w, http.StatusOK, res)

		case rest == "oauth/start" && r.Method == http.MethodPost:
			if !stepUp() {
				return
			}
			var in struct {
				Provider     string `json:"provider"`
				ClientID     string `json:"clientId"`
				ClientSecret string `json:"clientSecret"`
			}
			if json.NewDecoder(io.LimitReader(r.Body, 8<<10)).Decode(&in) != nil {
				bad()
				return
			}
			res, err := f.AIQuota.StartOAuthWithSecret(in.Provider, in.ClientID, in.ClientSecret)
			if err != nil {
				fail(err)
				return
			}
			writeJSON(w, http.StatusOK, res)

		case rest == "oauth/exchange" && r.Method == http.MethodPost:
			if !stepUp() {
				return
			}
			var in struct {
				State        string `json:"state"`
				Input        string `json:"input"`
				ClientSecret string `json:"clientSecret"`
			}
			if json.NewDecoder(io.LimitReader(r.Body, 16<<10)).Decode(&in) != nil {
				bad()
				return
			}
			res, err := f.AIQuota.ExchangeOAuthWithSecret(ctx, in.State, in.Input, in.ClientSecret)
			if err != nil {
				f.record(ctx, "aiquota.oauth", "failure", nil)
				fail(err)
				return
			}
			f.record(ctx, "aiquota.oauth", "success", map[string]string{"provider": res.Provider})
			writeJSON(w, http.StatusOK, res)

		case strings.HasPrefix(rest, "accounts/"):
			sub := strings.TrimPrefix(rest, "accounts/")
			id, tail, hasTail := strings.Cut(sub, "/")
			if id == "" || strings.Contains(id, "/") {
				problem.NotFound(w, r)
				return
			}
			switch {
			case !hasTail && r.Method == http.MethodGet:
				acct, err := f.AIQuota.Get(ctx, id)
				if err != nil {
					fail(err)
					return
				}
				writeJSON(w, http.StatusOK, acct)

			case !hasTail && r.Method == http.MethodPut:
				if !stepUp() {
					return
				}
				var sp aiquota.Spec
				if json.NewDecoder(io.LimitReader(r.Body, 64<<10)).Decode(&sp) != nil {
					bad()
					return
				}
				sp.ID = id
				acct, err := f.AIQuota.Save(ctx, sp)
				if err != nil {
					f.record(ctx, "aiquota.save", "failure", map[string]string{"id": id})
					fail(err)
					return
				}
				f.record(ctx, "aiquota.save", "success", map[string]string{"provider": acct.Provider, "id": acct.ID})
				writeJSON(w, http.StatusOK, acct)

			case !hasTail && r.Method == http.MethodPatch:
				var p aiquota.PatchSpec
				if json.NewDecoder(io.LimitReader(r.Body, 16<<10)).Decode(&p) != nil {
					bad()
					return
				}
				acct, err := f.AIQuota.Patch(ctx, id, p)
				if err != nil {
					fail(err)
					return
				}
				f.record(ctx, "aiquota.patch", "success", map[string]string{"id": id, "visibility": acct.Visibility})
				writeJSON(w, http.StatusOK, acct)

			case !hasTail && r.Method == http.MethodDelete:
				if !stepUp() {
					return
				}
				if err := f.AIQuota.Delete(ctx, id); err != nil {
					fail(err)
					return
				}
				f.record(ctx, "aiquota.delete", "success", map[string]string{"id": id})
				w.WriteHeader(http.StatusNoContent)

			case tail == "refresh" && r.Method == http.MethodPost:
				force := r.URL.Query().Get("force") == "1"
				acct, err := f.AIQuota.RefreshAccount(ctx, id, force, f.Notif)
				if err != nil {
					fail(err)
					return
				}
				writeJSON(w, http.StatusOK, acct)

			case tail == "history" && r.Method == http.MethodGet:
				hours := 24
				if raw := r.URL.Query().Get("hours"); raw != "" {
					if n, err := strconv.Atoi(raw); err == nil {
						hours = n
					}
				}
				pts, err := f.AIQuota.History(ctx, id, hours)
				if err != nil {
					fail(err)
					return
				}
				writeJSON(w, http.StatusOK, map[string]any{"points": pts})

			default:
				problem.NotFound(w, r)
			}

		default:
			problem.NotFound(w, r)
		}
	})
}
