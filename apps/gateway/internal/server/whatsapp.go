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

// WAHandler serves /v1/wa/*: the connection to OpenWA and the session that sends. routeRules limits it to the admin.
func (f *Features) WAHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rest := strings.TrimPrefix(r.URL.Path, "/v1/wa/")
		ctx := r.Context()
		bad := func() { problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Bad Request") }
		fail := func(err error) {
			switch {
			case errors.Is(err, wax.ErrNotConnected):
				problem.Write(w, r, http.StatusConflict, "whatsapp_not_connected", "WhatsApp is not connected")
			case errors.Is(err, wax.ErrBadConfig):
				bad()
			case errors.Is(err, wax.ErrRejected):
				problem.Write(w, r, http.StatusBadRequest, "whatsapp_key_rejected", "OpenWA did not accept this API key")
			case errors.Is(err, wax.ErrNoSession):
				problem.Write(w, r, http.StatusBadRequest, "whatsapp_session_unknown", "OpenWA has no such session")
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
			if err := f.WA.Disconnect(ctx); err != nil {
				fail(err)
				return
			}
			f.record(ctx, "whatsapp.disconnect", "success", nil)
			w.WriteHeader(http.StatusNoContent)
		case rest == "connection/test" && r.Method == http.MethodPost:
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
		case rest == "sessions" && r.Method == http.MethodGet:
			list, err := f.WA.Sessions(ctx)
			if err != nil {
				fail(err)
				return
			}
			writeJSON(w, http.StatusOK, map[string]any{"items": list})
		case rest == "session" && r.Method == http.MethodPut:
			var in struct {
				Session string `json:"session"`
			}
			if json.NewDecoder(io.LimitReader(r.Body, 1<<10)).Decode(&in) != nil {
				bad()
				return
			}
			info, err := f.WA.UseSession(ctx, in.Session)
			if err != nil {
				fail(err)
				return
			}
			f.record(ctx, "whatsapp.session", "success", map[string]string{"session": info.Session})
			writeJSON(w, http.StatusOK, info)
		default:
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		}
	})
}
