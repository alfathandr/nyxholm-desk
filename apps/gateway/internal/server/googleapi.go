package server

import (
	"errors"
	"io"
	"net/http"
	"strings"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/gapi"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

// GoogleAPIHandler serves /v1/google/{account}/{product}/…: the allowlisted Google API proxy (Calendar, Tasks, Drive files, Gmail,
// People). {account} is "primary" for the Planner products or a Mail account id. The session gate is applied by the caller.
func (f *Features) GoogleAPIHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rest := strings.TrimPrefix(r.URL.Path, "/v1/google/")
		acct, rest, ok := strings.Cut(rest, "/")
		product, path, ok2 := strings.Cut(rest, "/")
		if !ok || !ok2 || acct == "" || product == "" {
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
			return
		}
		path = "/" + path
		allowed, stepUp := gapi.Match(product, r.Method, path)
		if !allowed {
			problem.Write(w, r, http.StatusForbidden, problem.CodeForbidden, "Forbidden")
			return
		}
		if stepUp {
			if err := f.Auth.RequireOperationStepUp(r.Context(), r); err != nil {
				problem.Write(w, r, http.StatusForbidden, problem.CodeStepUpRequired, "Step-up verification required")
				return
			}
		}
		body, err := io.ReadAll(io.LimitReader(r.Body, gapi.MaxBody+1))
		if err != nil || len(body) > gapi.MaxBody {
			problem.Write(w, r, http.StatusRequestEntityTooLarge, problem.CodeTooLarge, "Payload too large")
			return
		}
		resp, err := f.GAPI.Do(r.Context(), gapi.Request{Account: acct, Product: product, Method: r.Method, Path: path, RawQuery: r.URL.RawQuery, Body: body, ContentType: r.Header.Get("Content-Type")})
		switch {
		case errors.Is(err, gapi.ErrNotAllowed):
			problem.Write(w, r, http.StatusForbidden, problem.CodeForbidden, "Forbidden")
			return
		case errors.Is(err, gapi.ErrNoAccount):
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
			return
		case errors.Is(err, gapi.ErrReconnect):
			problem.Write(w, r, http.StatusConflict, "google_reconnect_required", "Google authorization must be renewed")
			return
		case errors.Is(err, gapi.ErrTooLarge):
			problem.Write(w, r, http.StatusRequestEntityTooLarge, problem.CodeTooLarge, "Payload too large")
			return
		case err != nil:
			problem.Write(w, r, http.StatusBadGateway, "upstream_failed", "Google is unavailable")
			return
		}
		if r.Method != http.MethodGet {
			code := "success"
			if resp.Status >= 400 {
				code = "failure"
			}
			f.record(r.Context(), "google.change", code, map[string]string{"product": product, "method": r.Method, "status": itoa(resp.Status)})
		}
		ct := resp.ContentType
		switch {
		case strings.HasPrefix(ct, "application/json"):
		case strings.HasPrefix(ct, "text/plain"), strings.HasPrefix(ct, "text/markdown"):
			ct = "text/plain; charset=utf-8"
		default:
			ct = "application/octet-stream"
			w.Header().Set("Content-Disposition", "attachment")
		}
		w.Header().Set("Content-Type", ct)
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Content-Security-Policy", "sandbox")
		w.WriteHeader(resp.Status)
		_, _ = w.Write(resp.Body) // #nosec G705 -- Google API data; content type pinned to json/plain/octet-stream, sandboxed, nosniff
	})
}
