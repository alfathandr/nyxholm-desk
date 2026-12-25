package server

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"strconv"
	"strings"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

// TradingPerformanceHandler serves GET /v1/trading/performance/summary: Period Start Balance,
// portfolio growth (trading PnL only), equity curve, cumulative net PnL and true max drawdown.
func (f *Features) TradingPerformanceHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.Trading == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
			return
		}
		rest := strings.TrimPrefix(r.URL.Path, "/v1/trading/performance/")
		if rest != "summary" {
			problem.Write(w, r, http.StatusNotFound, "not_found", "Not Found")
			return
		}
		if r.Method != http.MethodGet && r.Method != http.MethodHead {
			w.Header().Set("Allow", "GET, HEAD")
			problem.Write(w, r, http.StatusMethodNotAllowed, "method_not_allowed", "Method Not Allowed")
			return
		}
		path := "/v1/trading/performance/summary"
		q := url.Values{}
		if raw := strings.TrimSpace(r.URL.Query().Get("seasonId")); raw != "" {
			if n, err := strconv.Atoi(raw); err == nil && n >= 1 && n <= 10000 {
				q.Set("seasonId", strconv.Itoa(n))
			}
		}
		if origin := strings.TrimSpace(r.URL.Query().Get("origin")); origin == "all" || origin == "ai" || origin == "manual" {
			q.Set("origin", origin)
		}
		if qs := q.Encode(); qs != "" {
			path += "?" + qs
		}
		ctx := httpctx.With(r.Context(), r, w)
		var out json.RawMessage
		if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, path, nil, "", &out); err != nil {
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
		writeJSON(w, http.StatusOK, out)
	})
}
