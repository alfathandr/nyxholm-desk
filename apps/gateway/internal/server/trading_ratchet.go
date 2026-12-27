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
	ratchetBodyMaxBytes = 4 << 10
)

var (
	positionIDRe = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,64}$`)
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
		body, ok := readSmallJSONBody(w, r, ratchetBodyMaxBytes)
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
