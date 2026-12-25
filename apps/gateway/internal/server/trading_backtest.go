package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

const (
	backtestPathPrefix   = "/v1/trading/backtest"
	backtestBodyMaxBytes = 256 << 10
)

// TradingBacktestHandler proxies /v1/trading/backtest/... (reports, runs, candles, coverage,
// diagnostics) to trading-engine. The query string is forwarded verbatim; POST bodies are capped.
func (f *Features) TradingBacktestHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.Trading == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
			return
		}
		rest := strings.TrimPrefix(r.URL.Path, backtestPathPrefix)
		if rest == "" || rest == "/" || strings.Contains(rest, "..") {
			problem.Write(w, r, http.StatusNotFound, "not_found", "Not Found")
			return
		}
		upstreamMethod := r.Method
		switch r.Method {
		case http.MethodGet, http.MethodHead:
			upstreamMethod = http.MethodGet
		case http.MethodPost:
		default:
			w.Header().Set("Allow", "GET, HEAD, POST")
			problem.Write(w, r, http.StatusMethodNotAllowed, "method_not_allowed", "Method Not Allowed")
			return
		}

		path := backtestPathPrefix + rest
		if r.URL.RawQuery != "" {
			path += "?" + r.URL.RawQuery
		}

		var body any
		if r.Method == http.MethodPost {
			raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, backtestBodyMaxBytes))
			if err != nil {
				var mbe *http.MaxBytesError
				if errors.As(err, &mbe) {
					problem.Write(w, r, http.StatusRequestEntityTooLarge, "payload_too_large", "Request body is too large")
					return
				}
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid request body")
				return
			}
			if trimmed := strings.TrimSpace(string(raw)); trimmed != "" {
				if !json.Valid(raw) {
					problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
					return
				}
				body = json.RawMessage(raw)
			}
		}

		ctx := httpctx.With(r.Context(), r, w)
		var out json.RawMessage
		status, err := f.Trading.ForwardJSON(ctx, upstreamMethod, path, body, "", &out)
		if err != nil {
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
			return
		}

		w.Header().Set("Cache-Control", "no-store")
		if r.Method == http.MethodHead {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			return
		}
		if status < 200 || status > 299 {
			status = http.StatusOK
		}
		writeJSON(w, status, out)
	})
}
