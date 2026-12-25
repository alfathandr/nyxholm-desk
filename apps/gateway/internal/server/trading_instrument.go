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

// TradingInstrumentHandler serves PUT /v1/trading/instrument to switch the active trading instrument.
func (f *Features) TradingInstrumentHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.Trading == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
			return
		}
		if r.Method != http.MethodPut {
			w.Header().Set("Allow", http.MethodPut)
			problem.Write(w, r, http.StatusMethodNotAllowed, "method_not_allowed", "Method Not Allowed")
			return
		}
		raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 4096))
		if err != nil || len(strings.TrimSpace(string(raw))) == 0 || !json.Valid(raw) {
			problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
			return
		}
		ctx := httpctx.With(r.Context(), r, w)
		var out json.RawMessage
		if _, err := f.Trading.ForwardJSON(ctx, http.MethodPut, "/v1/trading/instrument", json.RawMessage(raw), r.Header.Get("Idempotency-Key"), &out); err != nil {
			f.record(ctx, "trading.instrument.set", "failure", nil)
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

		// Clear public chart cache immediately so switched instruments never serve stale candles.
		publicChartMu.Lock()
		clear(publicChartCache)
		publicChartMu.Unlock()

		var reqMeta struct {
			Instrument string `json:"instrument"`
		}
		_ = json.Unmarshal(raw, &reqMeta)
		var meta map[string]string
		if inst := strings.TrimSpace(reqMeta.Instrument); inst != "" {
			meta = map[string]string{"instrument": inst}
		}
		f.record(ctx, "trading.instrument.set", "success", meta)
		w.Header().Set("Cache-Control", "no-store")
		writeJSON(w, http.StatusOK, out)
	})
}
