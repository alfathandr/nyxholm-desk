package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

// TradingIndicatorSettingsHandler serves GET and PUT /v1/trading/indicator-settings, the
// persisted indicator parameters shared by the chart, the AI context and MCP tools.
func (f *Features) TradingIndicatorSettingsHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.Trading == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
			return
		}
		if r.Method != http.MethodGet && r.Method != http.MethodPut {
			w.Header().Set("Allow", "GET, PUT")
			problem.Write(w, r, http.StatusMethodNotAllowed, "method_not_allowed", "Method Not Allowed")
			return
		}
		ctx := httpctx.With(r.Context(), r, w)
		path := "/v1/trading/indicator-settings"
		var body any
		if r.Method == http.MethodPut {
			raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 4096))
			if err != nil || len(strings.TrimSpace(string(raw))) == 0 || !json.Valid(raw) {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
				return
			}
			body = json.RawMessage(raw)
			if rev := strings.TrimSpace(r.URL.Query().Get("expectedRevision")); rev != "" {
				if n, convErr := strconv.Atoi(rev); convErr == nil && n >= 0 {
					path += "?expectedRevision=" + url.QueryEscape(strconv.Itoa(n))
				}
			}
		}
		var out json.RawMessage
		if _, err := f.Trading.ForwardJSON(ctx, r.Method, path, body, "", &out); err != nil {
			if r.Method == http.MethodPut {
				f.record(ctx, "trading.indicator_settings.set", "failure", nil)
			}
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
		if r.Method == http.MethodPut {
			f.record(ctx, "trading.indicator_settings.set", "success", nil)
		}
		w.Header().Set("Cache-Control", "no-store")
		writeJSON(w, http.StatusOK, out)
	})
}
