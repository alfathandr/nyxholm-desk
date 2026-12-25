package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"strings"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

const (
	seasonPathPrefix   = "/v1/trading/season/"
	seasonBodyMaxBytes = 4 << 10
)

var (
	seasonArchiveIDRe = regexp.MustCompile(`^[A-Za-z0-9]{8,64}$`)
	positionIDRe      = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,64}$`)
)

func writeTradingUpstreamErr(w http.ResponseWriter, r *http.Request, err error) {
	var up *tradingx.UpstreamProblem
	if errors.As(err, &up) {
		msg := up.Title
		if up.Detail != "" {
			msg = up.Detail
		}
		problem.Write(w, r, up.Status, up.Code, msg)
		return
	}
	var pe *problem.Error
	if errors.As(err, &pe) {
		problem.Write(w, r, pe.Status, pe.Code, pe.Title)
		return
	}
	problem.Write(w, r, http.StatusBadGateway, "trading_unavailable", "Trading engine is unavailable")
}

// readSmallJSONBody reads an optional JSON object body capped at max bytes.
func readSmallJSONBody(w http.ResponseWriter, r *http.Request, max int64) (any, bool) {
	raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, max))
	if err != nil {
		var mbe *http.MaxBytesError
		if errors.As(err, &mbe) {
			problem.Write(w, r, http.StatusRequestEntityTooLarge, "payload_too_large", "Request body is too large")
			return nil, false
		}
		problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid request body")
		return nil, false
	}
	if strings.TrimSpace(string(raw)) == "" {
		return nil, true
	}
	if !json.Valid(raw) {
		problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
		return nil, false
	}
	return json.RawMessage(raw), true
}

// TradingSeasonHandler serves /v1/trading/season/*: POST reset (archive + new baseline), GET
// archives and GET archives/{id}/download?format=json|csv (session gated, forwarded to trading-engine).
func (f *Features) TradingSeasonHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.Trading == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
			return
		}
		rest := strings.TrimPrefix(r.URL.Path, seasonPathPrefix)
		ctx := httpctx.With(r.Context(), r, w)

		switch {
		case rest == "reset" && r.Method == http.MethodPost:
			body, ok := readSmallJSONBody(w, r, seasonBodyMaxBytes)
			if !ok {
				return
			}
			var out json.RawMessage
			if _, err := f.Trading.ForwardJSON(ctx, http.MethodPost, "/v1/trading/season/reset", body, "", &out); err != nil {
				f.record(ctx, "trading.season.reset", "failure", nil)
				writeTradingUpstreamErr(w, r, err)
				return
			}
			f.record(ctx, "trading.season.reset", "success", nil)
			w.Header().Set("Cache-Control", "no-store")
			writeJSON(w, http.StatusOK, out)

		case rest == "archives" && r.Method == http.MethodGet:
			var out json.RawMessage
			if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/season/archives", nil, "", &out); err != nil {
				writeTradingUpstreamErr(w, r, err)
				return
			}
			w.Header().Set("Cache-Control", "no-store")
			writeJSON(w, http.StatusOK, out)

		case strings.HasPrefix(rest, "archives/") && strings.HasSuffix(rest, "/download") && r.Method == http.MethodGet:
			id := strings.TrimSuffix(strings.TrimPrefix(rest, "archives/"), "/download")
			if !seasonArchiveIDRe.MatchString(id) {
				problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
				return
			}
			format := "json"
			if v := strings.TrimSpace(r.URL.Query().Get("format")); v == "csv" || v == "json" {
				format = v
			}
			path := "/v1/trading/season/archives/" + url.PathEscape(id) + "/download?format=" + format
			status, ct, cd, raw, err := f.Trading.ForwardRaw(ctx, http.MethodGet, path)
			if err != nil {
				writeTradingUpstreamErr(w, r, err)
				return
			}
			w.Header().Set("Cache-Control", "no-store")
			if ct != "" {
				w.Header().Set("Content-Type", ct)
			}
			if cd != "" {
				w.Header().Set("Content-Disposition", cd)
			}
			w.WriteHeader(status)
			_, _ = w.Write(raw)

		default:
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		}
	})
}

// TradingRatchetPermissionHandler serves POST /v1/trading/positions/{id}/ratchet-permission, the
// owner toggle that lets the Python Ratchet manage a MANUAL/EXTERNAL position.
func (f *Features) TradingRatchetPermissionHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.Trading == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
			return
		}
		id := r.PathValue("id")
		if !positionIDRe.MatchString(id) {
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
			return
		}
		body, ok := readSmallJSONBody(w, r, seasonBodyMaxBytes)
		if !ok {
			return
		}
		if body == nil {
			problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "allowed is required")
			return
		}
		ctx := httpctx.With(r.Context(), r, w)
		var out json.RawMessage
		path := "/v1/trading/positions/" + url.PathEscape(id) + "/ratchet-permission"
		if _, err := f.Trading.ForwardJSON(ctx, http.MethodPost, path, body, "", &out); err != nil {
			f.record(ctx, "trading.position.ratchet_permission", "failure", nil)
			writeTradingUpstreamErr(w, r, err)
			return
		}
		f.record(ctx, "trading.position.ratchet_permission", "success", nil)
		w.Header().Set("Cache-Control", "no-store")
		writeJSON(w, http.StatusOK, out)
	})
}
