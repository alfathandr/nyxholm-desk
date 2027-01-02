package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

// forwarded are the engine routes that need nothing from the gateway but its access rule. The value is the action
// written to the audit, empty for a read and for the private notes of the journal.
var forwarded = map[string]string{
	"POST /v1/trading/positions/close-many":               "trading.positions.close_many",
	"POST /v1/trading/positions/{id}/close-by":            "trading.position.close_by",
	"PUT /v1/trading/positions/{id}/trailing":             "trading.position.trailing.set",
	"DELETE /v1/trading/positions/{id}/trailing":          "trading.position.trailing.clear",
	"PUT /v1/trading/positions/{id}/scale-out":            "trading.position.scale_out.set",
	"DELETE /v1/trading/positions/{id}/scale-out":         "trading.position.scale_out.clear",
	"GET /v1/trading/history/orders":                      "",
	"GET /v1/trading/journal":                             "",
	"GET /v1/trading/journal/{id}":                        "",
	"PUT /v1/trading/journal/{id}":                        "",
	"PUT /v1/trading/journal/days/{day}":                  "",
	"GET /v1/trading/instruments/{instrument}/conditions": "",
	"GET /v1/trading/exness-account":                      "",
	"PUT /v1/trading/exness-account/leverage":             "trading.exness.leverage",
	"PUT /v1/trading/exness-account/execution-type":       "trading.exness.execution_type",
	"POST /v1/trading/exness-account/deposit":             "trading.exness.deposit",
	"GET /v1/trading/signal-report":                       "",
	"POST /v1/trading/signal-report":                      "",
	"DELETE /v1/trading/signal-report":                    "",
	"GET /v1/trading/alarms":                              "",
	"POST /v1/trading/alarms":                             "",
	"PUT /v1/trading/alarms/margin":                       "trading.alarms.margin",
	"PUT /v1/trading/alarms/{id}":                         "",
	"DELETE /v1/trading/alarms/{id}":                      "",
}

// forwardHandler sends the request to the caller's own engine as it is.
func (f *Features) forwardHandler(action string) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.Trading == nil {
			problem.Respond(f.Log)(w, r, errTradingUnavailable)
			return
		}
		raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 16<<10))
		if err != nil || (len(raw) > 0 && !json.Valid(raw)) {
			problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
			return
		}
		var body any
		if len(raw) > 0 {
			body = json.RawMessage(raw)
		}
		path := r.URL.EscapedPath()
		if r.URL.RawQuery != "" {
			path += "?" + r.URL.RawQuery
		}
		ctx := httpctx.With(r.Context(), r, w)
		var out json.RawMessage
		status, err := f.Trading.ForwardJSON(ctx, r.Method, path, body, r.Header.Get("Idempotency-Key"), &out)
		if action != "" {
			outcome := "success"
			if err != nil {
				outcome = "failure"
			}
			detail := map[string]string{}
			if id := r.PathValue("id"); id != "" {
				detail["id"] = id
			}
			if len(raw) > 0 {
				detail["request"] = strings.TrimSpace(string(raw))
			}
			f.record(ctx, action, outcome, detail)
		}
		if err != nil {
			var known *problem.Error
			if !errors.As(err, &known) {
				err = mapTradingErr(err)
			}
			problem.Respond(f.Log)(w, r, err)
			return
		}
		w.Header().Set("Cache-Control", "no-store")
		writeJSON(w, status, out)
	})
}
