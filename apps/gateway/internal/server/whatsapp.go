package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax"
)

const waMaxBody = 32 << 20

// waMedia are the content types passed through from OpenWA media; everything else is forced to a download.
var waMedia = map[string]bool{"image/png": true, "image/jpeg": true, "image/gif": true, "image/webp": true, "audio/ogg": true, "audio/mpeg": true, "audio/mp4": true, "audio/webm": true, "video/mp4": true, "video/webm": true, "application/pdf": true}

// WAHandler serves /v1/wa/*: the connection to OpenWA and the allowlisted OpenWA proxy (WA-01…WA-46). The session gate is applied by
// the caller; step-up protects everything that changes the connection or the session itself (WA-03).
func (f *Features) WAHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rest := strings.TrimPrefix(r.URL.Path, "/v1/wa/")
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
			switch {
			case errors.Is(err, wax.ErrNotConnected):
				problem.Write(w, r, http.StatusConflict, "whatsapp_not_connected", "WhatsApp is not connected")
			case errors.Is(err, wax.ErrBadConfig):
				bad()
			case errors.Is(err, wax.ErrRejected):
				problem.Write(w, r, http.StatusBadRequest, "whatsapp_key_rejected", "OpenWA did not accept this API key")
			case errors.Is(err, wax.ErrNotAllowed):
				problem.Write(w, r, http.StatusForbidden, problem.CodeForbidden, "Forbidden")
			case errors.Is(err, wax.ErrRate):
				problem.Write(w, r, http.StatusTooManyRequests, "whatsapp_rate_limited", "Too many messages per minute")
			case errors.Is(err, wax.ErrUpstream):
				problem.Write(w, r, http.StatusBadGateway, "upstream_failed", "OpenWA is unavailable")
			default:
				problem.Write(w, r, http.StatusInternalServerError, "internal", "Internal Server Error")
			}
		}
		type connIn struct {
			URL          string `json:"url"`
			APIKey       string `json:"apiKey"`
			AllowPrivate bool   `json:"allowPrivate"`
		}
		switch {
		case rest == "connection" && r.Method == http.MethodGet:
			info, err := f.WA.Info(ctx)
			if err != nil {
				fail(err)
				return
			}
			writeJSON(w, http.StatusOK, info)
		case rest == "connection" && r.Method == http.MethodPut:
			if !stepUp() {
				return
			}
			var in connIn
			if json.NewDecoder(io.LimitReader(r.Body, 8<<10)).Decode(&in) != nil {
				bad()
				return
			}
			info, err := f.WA.Connect(ctx, in.URL, in.APIKey, in.AllowPrivate)
			if err != nil {
				f.record(ctx, "whatsapp.connect", "failure", nil)
				fail(err)
				return
			}
			f.record(ctx, "whatsapp.connect", "success", map[string]string{"url": info.URL})
			writeJSON(w, http.StatusOK, info)
		case rest == "connection" && r.Method == http.MethodDelete:
			if !stepUp() {
				return
			}
			if err := f.WA.Disconnect(ctx); err != nil {
				fail(err)
				return
			}
			f.record(ctx, "whatsapp.disconnect", "success", nil)
			w.WriteHeader(http.StatusNoContent)
		case rest == "connection/test" && r.Method == http.MethodPost:
			if !stepUp() {
				return
			}
			var in connIn
			if json.NewDecoder(io.LimitReader(r.Body, 8<<10)).Decode(&in) != nil {
				bad()
				return
			}
			v, err := f.WA.Test(ctx, in.URL, in.APIKey, in.AllowPrivate)
			if err != nil {
				fail(err)
				return
			}
			writeJSON(w, http.StatusOK, map[string]string{"version": v})
		case strings.HasPrefix(rest, "api/"):
			path := "/" + rest
			if wax.StepUp(r.Method, path) && !stepUp() {
				return
			}
			body, err := io.ReadAll(io.LimitReader(r.Body, waMaxBody+1))
			if err != nil || len(body) > waMaxBody {
				problem.Write(w, r, http.StatusRequestEntityTooLarge, problem.CodeTooLarge, "Payload too large")
				return
			}
			code, out, ctype, err := f.WA.Proxy(ctx, r.Method, path, r.URL.RawQuery, body, r.Header.Get("Content-Type"))
			if err != nil {
				fail(err)
				return
			}
			if r.Method != http.MethodGet && wax.StepUp(r.Method, path) {
				outcome := "success"
				if code >= 400 {
					outcome = "failure"
				}
				f.record(ctx, "whatsapp.session", outcome, map[string]string{"method": r.Method, "path": path})
			}
			ct := strings.ToLower(strings.TrimSpace(strings.Split(ctype, ";")[0]))
			switch {
			case ct == "application/json" || ct == "text/plain":
				w.Header().Set("Content-Type", ctype)
			case waMedia[ct]:
				w.Header().Set("Content-Type", ct)
				w.Header().Set("Content-Security-Policy", "sandbox")
			default:
				w.Header().Set("Content-Type", "application/octet-stream")
				w.Header().Set("Content-Disposition", "attachment")
			}
			w.Header().Set("Cache-Control", "private, no-store")
			w.WriteHeader(code)
			_, _ = w.Write(out) // #nosec G705 -- content type is pinned to data types or sandboxed media; nosniff is set globally
		default:
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		}
	})
}
