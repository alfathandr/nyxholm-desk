package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/cfx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

const cfMaxBody = 2 << 20

// CFHandler serves /v1/cloudflare/*: token management and the allowlisted Cloudflare API proxy. The session gate is applied by
// the caller; step-up is enforced here for adding/removing tokens and for every delete (CF-04).
func (f *Features) CFHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rest := strings.TrimPrefix(r.URL.Path, "/v1/cloudflare/")
		ctx := r.Context()
		stepUp := func() bool {
			if err := f.Auth.RequireOperationStepUp(ctx, r); err != nil {
				problem.Write(w, r, http.StatusForbidden, problem.CodeStepUpRequired, "Step-up verification required")
				return false
			}
			return true
		}
		bad := func() { problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Bad Request") }
		if f.R2 != nil && f.serveR2(w, r, rest) {
			return
		}
		switch {
		case rest == "accounts" && r.Method == http.MethodGet:
			items, err := f.CF.List(ctx)
			if err != nil {
				problem.Write(w, r, http.StatusInternalServerError, "internal", "Internal Server Error")
				return
			}
			writeJSON(w, http.StatusOK, map[string]any{"items": items})
		case rest == "accounts" && r.Method == http.MethodPost:
			if !stepUp() {
				return
			}
			var in struct{ Label, Token, AccountID string }
			if json.NewDecoder(io.LimitReader(r.Body, 8<<10)).Decode(&in) != nil {
				bad()
				return
			}
			a, err := f.CF.AddWithAccount(ctx, in.Label, in.Token, in.AccountID)
			if err != nil {
				f.record(ctx, "cloudflare.connect", "failure", nil)
				if errors.Is(err, cfx.ErrBadToken) {
					problem.Write(w, r, http.StatusBadRequest, "cloudflare_token_rejected", "Cloudflare did not accept this token")
				} else {
					problem.Write(w, r, http.StatusBadGateway, "upstream_failed", "Cloudflare is unavailable")
				}
				return
			}
			f.record(ctx, "cloudflare.connect", "success", map[string]string{"label": a.Label})
			writeJSON(w, http.StatusOK, a)
		case strings.HasPrefix(rest, "accounts/") && r.Method == http.MethodDelete:
			if !stepUp() {
				return
			}
			if err := f.CF.Delete(ctx, strings.TrimPrefix(rest, "accounts/")); err != nil {
				problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
				return
			}
			f.record(ctx, "cloudflare.disconnect", "success", nil)
			w.WriteHeader(http.StatusNoContent)
		default:
			id, path, ok := strings.Cut(rest, "/api")
			if !ok || id == "" || strings.Contains(id, "/") || !strings.HasPrefix(path, "/") {
				problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
				return
			}
			if cfx.Destructive(r.Method, path) && !stepUp() {
				return
			}
			body, err := io.ReadAll(io.LimitReader(r.Body, cfMaxBody+1))
			if err != nil || len(body) > cfMaxBody {
				problem.Write(w, r, http.StatusRequestEntityTooLarge, problem.CodeTooLarge, "Payload too large")
				return
			}
			code, out, ctype, err := f.CF.Proxy(ctx, id, r.Method, path, r.URL.RawQuery, body, r.Header.Get("Content-Type"))
			switch {
			case errors.Is(err, cfx.ErrNotAllowed):
				problem.Write(w, r, http.StatusForbidden, problem.CodeForbidden, "Forbidden")
				return
			case errors.Is(err, cfx.ErrNotFound):
				problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
				return
			case err != nil:
				problem.Write(w, r, http.StatusBadGateway, "upstream_failed", "Cloudflare is unavailable")
				return
			}
			if r.Method != http.MethodGet && r.Method != http.MethodHead {
				d := map[string]string{"method": r.Method, "path": cfAuditPath(path), "status": itoa(code)}
				if cfx.IsDNSWrite(r.Method, path) {
					var rec struct{ Type, Name, Content string }
					if json.Unmarshal(body, &rec) == nil {
						d["type"], d["name"], d["content"] = rec.Type, rec.Name, rec.Content
					}
				}
				outcome := "success"
				if code >= 400 {
					outcome = "failure"
				}
				f.record(ctx, "cloudflare.change", outcome, d)
			}
			// Only data types are passed through; anything else is forced to a download type (nosniff is set globally).
			if !strings.HasPrefix(ctype, "application/json") && !strings.HasPrefix(ctype, "text/plain") {
				ctype = "application/octet-stream"
			}
			w.Header().Set("Content-Type", ctype)
			w.Header().Set("Cache-Control", "no-store")
			w.WriteHeader(code)
			_, _ = w.Write(out) // #nosec G705 -- JSON/plain data from Cloudflare, never rendered as HTML (content type pinned, nosniff)
		}
	})
}

// cfAuditPath shortens ids so the audit line stays readable but still names the resource type.
func cfAuditPath(p string) string {
	parts := strings.Split(p, "/")
	for i, s := range parts {
		if len(s) == 32 {
			parts[i] = s[:8]
		}
	}
	return strings.Join(parts, "/")
}

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}
