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

// TradingOrderBookHandler serves GET (and HEAD) /v1/trading/orderbook to proxy
// Level 2 orderbook snapshots from trading-engine.
func (f *Features) TradingOrderBookHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.Trading == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
			return
		}
		if r.Method != http.MethodGet && r.Method != http.MethodHead {
			w.Header().Set("Allow", "GET, HEAD")
			problem.Write(w, r, http.StatusMethodNotAllowed, "method_not_allowed", "Method Not Allowed")
			return
		}
		path := "/v1/trading/orderbook"
		if rawDepth := strings.TrimSpace(r.URL.Query().Get("depth")); rawDepth != "" {
			if n, err := strconv.Atoi(rawDepth); err == nil && n >= 1 && n <= 500 {
				path += "?depth=" + url.QueryEscape(strconv.Itoa(n))
			}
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
