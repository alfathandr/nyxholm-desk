package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

// TradingAutopilotHandler serves /v1/trading/autopilot/* (Always-On Autonomous AI Trader
// state, configuration, start/stop, and on-demand single-cycle execution).
func (f *Features) TradingAutopilotHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.Trading == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
			return
		}
		rest := strings.TrimPrefix(r.URL.Path, "/v1/trading/autopilot/")
		ctx := httpctx.With(r.Context(), r, w)

		writeTradingErr := func(err error) {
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

		switch {
		case (rest == "history-view" && (r.Method == http.MethodGet || r.Method == http.MethodPost)) ||
			(rest == "public-chart" && (r.Method == http.MethodGet || r.Method == http.MethodPut)) ||
			((rest == "reset-analysis" || rest == "halt-reset") && r.Method == http.MethodPost):
			var body any
			if r.Method != http.MethodGet && rest != "reset-analysis" && rest != "halt-reset" {
				raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 4096))
				if err != nil || !json.Valid(raw) {
					problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid settings request")
					return
				}
				body = json.RawMessage(raw)
			}
			var out json.RawMessage
			path := "/v1/trading/autopilot/" + rest
			if mode := r.URL.Query().Get("mode"); rest == "history-view" && mode == "real" {
				path += "?mode=" + mode
			}
			if _, err := f.Trading.ForwardJSON(ctx, r.Method, path, body, "", &out); err != nil {
				writeTradingErr(err)
				return
			}
			if r.Method != http.MethodGet {
				f.record(ctx, "trading.autopilot."+rest, "success", nil)
			}
			w.Header().Set("Cache-Control", "no-store")
			writeJSON(w, http.StatusOK, out)

		case (rest == "reevaluate-now" || rest == "override") && r.Method == http.MethodPost:
			var body any
			if rest == "override" {
				raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 1024))
				var req struct {
					Action string `json:"action"`
				}
				if err != nil || json.Unmarshal(raw, &req) != nil {
					problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid override request")
					return
				}
				switch req.Action {
				case "turn_on", "turn_off", "skip_cooldown", "reevaluate_now":
				default:
					problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Unknown override action")
					return
				}
				body = map[string]string{"action": req.Action}
			}
			var out json.RawMessage
			if _, err := f.Trading.ForwardJSON(ctx, http.MethodPost, "/v1/trading/autopilot/"+rest, body, "", &out); err != nil {
				writeTradingErr(err)
				return
			}
			f.record(ctx, "trading.autopilot."+rest, "success", nil)
			w.Header().Set("Cache-Control", "no-store")
			writeJSON(w, http.StatusOK, out)

		case rest == "state" && r.Method == http.MethodGet:
			path := "/v1/trading/autopilot/state"
			if rawLimit := strings.TrimSpace(r.URL.Query().Get("logLimit")); rawLimit != "" {
				if n, err := strconv.Atoi(rawLimit); err == nil && n >= 1 && n <= 100 {
					path += "?logLimit=" + url.QueryEscape(strconv.Itoa(n))
				}
			}
			var out json.RawMessage
			if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, path, nil, "", &out); err != nil {
				writeTradingErr(err)
				return
			}
			writeJSON(w, http.StatusOK, out)

		case rest == "config" && r.Method == http.MethodGet:
			var out json.RawMessage
			if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/autopilot/config", nil, "", &out); err != nil {
				writeTradingErr(err)
				return
			}
			w.Header().Set("Cache-Control", "no-store")
			writeJSON(w, http.StatusOK, out)

		case rest == "journal" && r.Method == http.MethodGet:
			q := url.Values{}
			if rawLimit := strings.TrimSpace(r.URL.Query().Get("limit")); rawLimit != "" {
				if n, err := strconv.Atoi(rawLimit); err == nil && n >= 1 && n <= 200 {
					q.Set("limit", strconv.Itoa(n))
				}
			}
			if mode := strings.TrimSpace(r.URL.Query().Get("mode")); mode == "real" {
				q.Set("mode", mode)
			}
			if origin := strings.TrimSpace(r.URL.Query().Get("origin")); origin == "all" || origin == "ai" || origin == "manual" {
				q.Set("origin", origin)
			}
			path := "/v1/trading/autopilot/journal"
			if qs := q.Encode(); qs != "" {
				path += "?" + qs
			}
			var out json.RawMessage
			if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, path, nil, "", &out); err != nil {
				writeTradingErr(err)
				return
			}
			w.Header().Set("Cache-Control", "no-store")
			writeJSON(w, http.StatusOK, out)

		case rest == "audit" && r.Method == http.MethodGet:
			q := buildAutopilotAuditQuery(r.URL.Query(), false)
			path := "/v1/trading/autopilot/audit"
			if qs := q.Encode(); qs != "" {
				path += "?" + qs
			}
			var out json.RawMessage
			if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, path, nil, "", &out); err != nil {
				writeTradingErr(err)
				return
			}
			w.Header().Set("Cache-Control", "no-store")
			writeJSON(w, http.StatusOK, out)

		case rest == "audit/session-logs" && r.Method == http.MethodGet:
			q := url.Values{}
			for _, key := range []string{"sessionId", "after", "through"} {
				if value := r.URL.Query().Get(key); value != "" {
					q.Set(key, value)
				}
			}
			var out json.RawMessage
			path := "/v1/trading/autopilot/audit/session-logs?" + q.Encode()
			if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, path, nil, "", &out); err != nil {
				writeTradingErr(err)
				return
			}
			w.Header().Set("Cache-Control", "no-store")
			writeJSON(w, http.StatusOK, out)

		case rest == "audit/export" && r.Method == http.MethodGet:
			_ = http.NewResponseController(w).SetWriteDeadline(time.Time{})
			q := buildAutopilotAuditQuery(r.URL.Query(), true)
			path := "/v1/trading/autopilot/audit/export"
			if qs := q.Encode(); qs != "" {
				path += "?" + qs
			}
			status, ct, cd, raw, err := f.Trading.ForwardRaw(ctx, http.MethodGet, path)
			if err != nil {
				writeTradingErr(err)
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

		case (rest == "config" && r.Method == http.MethodPut) ||
			((rest == "start" || rest == "stop" || rest == "run-now") && r.Method == http.MethodPost):
			if rest == "run-now" {
				_ = http.NewResponseController(w).SetWriteDeadline(time.Time{})
			}
			var body any
			raw, _ := io.ReadAll(io.LimitReader(r.Body, 64<<10))
			if len(strings.TrimSpace(string(raw))) > 0 {
				var parsed map[string]any
				if decErr := json.Unmarshal(raw, &parsed); decErr != nil {
					problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
					return
				}
				body = parsed
			}

			upstreamPath := "/v1/trading/autopilot/" + rest
			var out json.RawMessage
			if _, err := f.Trading.ForwardJSON(ctx, r.Method, upstreamPath, body, r.Header.Get("Idempotency-Key"), &out); err != nil {
				f.record(ctx, "trading.autopilot."+rest, "failure", nil)
				writeTradingErr(err)
				return
			}
			f.record(ctx, "trading.autopilot."+rest, "success", nil)
			writeJSON(w, http.StatusOK, out)

		default:
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		}
	})
}

func buildAutopilotAuditQuery(in url.Values, isExport bool) url.Values {
	q := url.Values{}
	if mode := strings.TrimSpace(in.Get("mode")); mode == "real" {
		q.Set("mode", mode)
	}
	if origin := strings.TrimSpace(in.Get("origin")); origin == "all" || origin == "ai" || origin == "manual" {
		q.Set("origin", origin)
	}
	for _, key := range []string{"sessionId", "engineType", "modelName", "from", "to"} {
		if val := strings.TrimSpace(in.Get(key)); val != "" {
			q.Set(key, val)
		}
	}
	maxLim := 1000
	if isExport {
		maxLim = 2000
		if fmtVal := strings.TrimSpace(in.Get("format")); fmtVal == "json" || fmtVal == "csv" {
			q.Set("format", fmtVal)
		}
		if scopeVal := strings.TrimSpace(in.Get("scope")); scopeVal == "trades" || scopeVal == "cycles" {
			q.Set("scope", scopeVal)
		}
	}
	if rawLimit := strings.TrimSpace(in.Get("limit")); rawLimit != "" {
		if n, err := strconv.Atoi(rawLimit); err == nil && n >= 1 && n <= maxLim {
			q.Set("limit", strconv.Itoa(n))
		}
	}
	return q
}
