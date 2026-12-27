package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

// maxPythonBotBodyBytes bounds python-bot request bodies (config documents are small JSON).
const maxPythonBotBodyBytes = 128 << 10

const pythonBotsBase = "/v1/trading/python-bots"

// pythonBotID matches the built-in bots and the imported ones, whose ids the engine makes up.
const pythonBotID = `(mm_hunter|trend_runner|custom_[0-9a-f]{8})`

var (
	pythonBotIDRe       = regexp.MustCompile(`^` + pythonBotID + `$`)
	pythonBotInstRe     = regexp.MustCompile(`^[A-Za-z0-9._/-]{1,20}$`)
	pythonBotEventRe    = regexp.MustCompile(`^[A-Za-z_]{1,40}$`)
	pythonBotSinceRe    = regexp.MustCompile(`^[0-9A-Za-z:.+\-]{1,40}$`)
	pythonBotDetailRe   = regexp.MustCompile(`^` + pythonBotsBase + `/` + pythonBotID + `$`)
	pythonBotFieldsRe   = regexp.MustCompile(`^[A-Za-z]{1,40}(,[A-Za-z]{1,40}){0,15}$`)
	pythonBotTimeframes = map[string]bool{"M1": true, "M5": true, "M15": true, "H1": true, "H4": true}
	pythonBotModes      = map[string]bool{"live": true}
	pythonBotWindows    = map[string]bool{"24h": true, "7d": true, "30d": true}
	pythonBotLifecyle   = map[string]bool{
		"start": true, "stop": true, "pause": true, "resume": true,
		"reset-cooldown": true, "reset-daily-state": true, "close-positions": true, "run-once": true,
	}
)

// pythonBotRoute resolves a /v1/trading/python-bots sub-path to the allowed method, the engine path,
// and the audit action name ("" for reads). ok=false means 404.
func pythonBotRoute(rest string) (method, enginePath, action string, ok bool) {
	parts := []string{}
	if rest != "" {
		parts = strings.Split(rest, "/")
	}
	switch {
	case len(parts) == 0:
		return http.MethodGet, pythonBotsBase, "", true
	case len(parts) == 1 && parts[0] == "coordination":
		// Method-dependent: GET read, PUT write. Resolved by the handler via pythonBotCoordinationMethod.
		return http.MethodGet, pythonBotsBase + "/coordination", "", true
	case len(parts) == 2 && parts[0] == "coordination" && parts[1] == "history":
		return http.MethodGet, pythonBotsBase + "/coordination/history", "", true
	case len(parts) == 1 && parts[0] == "reset-daily-state-all":
		return http.MethodPost, pythonBotsBase + "/reset-daily-state-all", "trading.pybots.reset_daily_state_all", true
	case len(parts) == 1 && parts[0] == "capabilities":
		return http.MethodGet, pythonBotsBase + "/capabilities", "", true
	case len(parts) == 2 && parts[0] == "config" && parts[1] == "batch":
		return http.MethodPost, pythonBotsBase + "/config/batch", "trading.pybots.config.batch", true
	case len(parts) == 3 && pythonBotIDRe.MatchString(parts[0]) && parts[1] == "config" && parts[2] == "schema":
		return http.MethodGet, pythonBotsBase + "/" + parts[0] + "/config/schema", "", true
	case len(parts) == 3 && pythonBotIDRe.MatchString(parts[0]) && parts[1] == "config" && parts[2] == "validate":
		return http.MethodPut, pythonBotsBase + "/" + parts[0] + "/config/validate", "", true
	case len(parts) == 1 && parts[0] == "pause-all":
		return http.MethodPost, pythonBotsBase + "/pause-all", "trading.pybots.pause_all", true
	case len(parts) == 1 && parts[0] == "audit":
		return http.MethodGet, pythonBotsBase + "/audit", "", true
	case len(parts) == 1 && parts[0] == "watch-chart":
		return http.MethodGet, pythonBotsBase + "/watch-chart", "", true
	case len(parts) == 1 && parts[0] == "chart-activity":
		return http.MethodGet, pythonBotsBase + "/chart-activity", "", true
	case len(parts) == 1 && pythonBotIDRe.MatchString(parts[0]):
		return http.MethodGet, pythonBotsBase + "/" + parts[0], "", true
	case len(parts) == 2 && pythonBotIDRe.MatchString(parts[0]) && parts[1] == "config":
		return http.MethodPut, pythonBotsBase + "/" + parts[0] + "/config", "trading.pybots.config.update", true
	case len(parts) == 3 && pythonBotIDRe.MatchString(parts[0]) && parts[1] == "config" && parts[2] == "history":
		return http.MethodGet, pythonBotsBase + "/" + parts[0] + "/config/history", "", true
	case len(parts) == 2 && pythonBotIDRe.MatchString(parts[0]) && pythonBotLifecyle[parts[1]]:
		return http.MethodPost, pythonBotsBase + "/" + parts[0] + "/" + parts[1],
			"trading.pybots." + strings.ReplaceAll(parts[1], "-", "_"), true
	}
	return "", "", "", false
}

// pbRoute describes the multi-method / body-checked routes added after the first control plane.
type pbRoute struct {
	enginePath   string
	action       string
	methods      []string
	bodyRequired bool
}

var pythonBotNameRe = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,40}$`)

// pythonBotRouteX resolves the routes that allow several methods or need a body. ok=false: not an X route.
func pythonBotRouteX(rest string) (pbRoute, bool) {
	parts := []string{}
	if rest != "" {
		parts = strings.Split(rest, "/")
	}
	n := len(parts)
	get := []string{http.MethodGet}
	post := []string{http.MethodPost}
	mk := func(path string, methods []string, action string) pbRoute {
		return pbRoute{enginePath: pythonBotsBase + path, methods: methods, action: action}
	}
	switch {
	case n == 1 && (parts[0] == "health" || parts[0] == "history" || parts[0] == "pause-status" ||
		parts[0] == "trades"):
		return mk("/"+parts[0], get, ""), true
	case n == 1 && parts[0] == "custom":
		r := mk("/custom", []string{http.MethodGet, http.MethodPost}, "trading.pybots.custom.import")
		r.bodyRequired = true
		return r, true
	case n == 2 && parts[0] == "custom" && parts[1] == "guide":
		return mk("/custom/guide", get, ""), true
	case n == 2 && parts[0] == "custom" && parts[1] == "check":
		r := mk("/custom/check", post, "")
		r.bodyRequired = true
		return r, true
	case n == 2 && parts[0] == "custom" && pythonBotIDRe.MatchString(parts[1]):
		return mk("/custom/"+parts[1], []string{http.MethodDelete}, "trading.pybots.custom.delete"), true
	case n == 2 && parts[0] == "audit" && parts[1] == "summary":
		return mk("/audit/summary", get, ""), true
	case n == 2 && parts[0] == "coordination" && parts[1] == "exposure":
		return mk("/coordination/exposure", get, ""), true
	case n == 1 && parts[0] == "live-multi-instrument":
		r := mk("/live-multi-instrument", []string{http.MethodGet, http.MethodPut}, "trading.pybots.live_multi_instrument.set")
		r.bodyRequired = true
		return r, true
	case n == 2 && parts[0] == "instruments" && parts[1] == "specs":
		return mk("/instruments/specs", get, ""), true
	case n == 2 && pythonBotIDRe.MatchString(parts[0]) && parts[1] == "release-unknown-orders":
		r := mk("/"+parts[0]+"/release-unknown-orders", post, "trading.pybots.release_unknown_orders")
		r.bodyRequired = true
		return r, true
	case n == 1 && parts[0] == "resume-all":
		r := mk("/resume-all", post, "trading.pybots.resume_all")
		r.bodyRequired = true
		return r, true
	case n == 2 && pythonBotIDRe.MatchString(parts[0]) && parts[1] == "ai-autopilot":
		r := mk("/"+parts[0]+"/ai-autopilot", []string{http.MethodPut}, "trading.pybots.ai_autopilot")
		r.bodyRequired = true
		return r, true
	case n == 2 && pythonBotIDRe.MatchString(parts[0]) && parts[1] == "health":
		return mk("/"+parts[0]+"/health", get, ""), true
	case n == 2 && pythonBotIDRe.MatchString(parts[0]) && (parts[1] == "effective-config" || parts[1] == "backtest"):
		switch parts[1] {
		case "effective-config":
			return mk("/"+parts[0]+"/effective-config", get, ""), true
		default:
			r := mk("/"+parts[0]+"/backtest", post, "trading.pybots.backtest")
			r.bodyRequired = true
			return r, true
		}
	case n == 2 && pythonBotIDRe.MatchString(parts[0]) && parts[1] == "replay":
		r := mk("/"+parts[0]+"/replay", []string{http.MethodGet, http.MethodPost, http.MethodDelete}, "")
		r.bodyRequired = true
		return r, true
	case n == 2 && pythonBotIDRe.MatchString(parts[0]) && parts[1] == "instrument":
		r := mk("/"+parts[0]+"/instrument", []string{http.MethodPut}, "trading.pybots.instrument.set")
		r.bodyRequired = true
		return r, true
	case n == 3 && pythonBotIDRe.MatchString(parts[0]) && parts[1] == "instruments" && pythonBotInstanceOK(parts[2]):
		r := mk("/"+parts[0]+"/instruments/"+parts[2], []string{http.MethodPut}, "trading.pybots.instrument.toggle")
		r.bodyRequired = true
		return r, true
	case n == 2 && pythonBotIDRe.MatchString(parts[0]) && parts[1] == "instrument-settings":
		return mk("/"+parts[0]+"/instrument-settings", get, ""), true
	case n == 3 && pythonBotIDRe.MatchString(parts[0]) && parts[1] == "instrument-settings" && pythonBotInstanceOK(parts[2]):
		// PUT writes (body required, ?dryRun=true supported); DELETE resets to defaults (body optional).
		r := mk("/"+parts[0]+"/instrument-settings/"+parts[2], []string{http.MethodPut, http.MethodDelete}, "trading.pybots.instrument_settings.update")
		r.bodyRequired = true
		return r, true
	}
	return pbRoute{}, false
}

// pythonBotInstanceOK validates an {instrument} path segment (no dot-only segments, so it cannot traverse).
func pythonBotInstanceOK(seg string) bool {
	return pythonBotInstRe.MatchString(seg) && strings.Trim(seg, ".") != ""
}

// pythonBotDefaultReason fills the audit reason the engine insists on when the desk sends none:
// the owner is never asked to type one.
func pythonBotDefaultReason(raw []byte) json.RawMessage {
	var m map[string]json.RawMessage
	if err := json.Unmarshal(raw, &m); err != nil || m == nil || m["reason"] != nil {
		return raw
	}
	m["reason"] = json.RawMessage(`"released from desk"`)
	out, err := json.Marshal(m)
	if err != nil {
		return raw
	}
	return out
}

// pythonBotBoolParam copies a strict true/false query value; anything else is rejected (400).
func pythonBotBoolParam(in, q url.Values, key string) bool {
	v := strings.TrimSpace(in.Get(key))
	if v == "" {
		return true
	}
	if v != "true" && v != "false" {
		return false
	}
	q.Set(key, v)
	return true
}

var pythonBotCursorRe = regexp.MustCompile(`^[A-Za-z0-9_=\-]{1,200}$`)

// pythonBotCommonTime copies and validates since/until.
func pythonBotCommonTime(in, q url.Values) bool {
	for _, k := range []string{"since", "until"} {
		if v := strings.TrimSpace(in.Get(k)); v != "" {
			if !pythonBotSinceRe.MatchString(v) {
				return false
			}
			q.Set(k, v)
		}
	}
	return true
}

func pythonBotIntParam(q url.Values, key string, lo, hi int) (string, bool) {
	raw := strings.TrimSpace(q.Get(key))
	if raw == "" {
		return "", true
	}
	n, err := strconv.Atoi(raw)
	if err != nil || n < lo || n > hi {
		return "", false
	}
	return strconv.Itoa(n), true
}

// pythonBotQuery whitelists and validates query params per read endpoint. ok=false means 400.
func pythonBotQuery(path string, in url.Values) (url.Values, bool) {
	q := url.Values{}
	setLimit := func(hi int) bool {
		v, ok := pythonBotIntParam(in, "limit", 1, hi)
		if v != "" {
			q.Set("limit", v)
		}
		return ok
	}
	switch {
	case path == pythonBotsBase+"/audit":
		if v := strings.TrimSpace(in.Get("botId")); v != "" {
			if !pythonBotIDRe.MatchString(v) {
				return nil, false
			}
			q.Set("botId", v)
		}
		if v := strings.TrimSpace(in.Get("instrument")); v != "" {
			if !pythonBotInstRe.MatchString(v) {
				return nil, false
			}
			q.Set("instrument", v)
		}
		if v := strings.TrimSpace(in.Get("eventType")); v != "" {
			if !pythonBotEventRe.MatchString(v) {
				return nil, false
			}
			q.Set("eventType", v)
		}
		if !pythonBotCommonTime(in, q) {
			return nil, false
		}
		if v := strings.TrimSpace(in.Get("skipReason")); v != "" {
			if !pythonBotEventRe.MatchString(v) {
				return nil, false
			}
			q.Set("skipReason", v)
		}
		if v := strings.TrimSpace(in.Get("cursor")); v != "" {
			if n, err := strconv.Atoi(v); err != nil || n < 1 {
				return nil, false
			}
			q.Set("cursor", v)
		}
		if !setLimit(1000) {
			return nil, false
		}
	case path == pythonBotsBase+"/audit/summary", path == pythonBotsBase+"/trades":
		if v := strings.TrimSpace(in.Get("botId")); v != "" {
			if !pythonBotIDRe.MatchString(v) {
				return nil, false
			}
			q.Set("botId", v)
		}
		if !pythonBotCommonTime(in, q) {
			return nil, false
		}
		if v := strings.TrimSpace(in.Get("window")); v != "" {
			if v != "1h" && !pythonBotWindows[v] {
				return nil, false
			}
			q.Set("window", v)
		}
		if v := strings.TrimSpace(in.Get("mode")); v != "" {
			if !pythonBotModes[v] {
				return nil, false
			}
			q.Set("mode", v)
		}
		if v := strings.TrimSpace(in.Get("skipReason")); v != "" {
			if !pythonBotEventRe.MatchString(v) {
				return nil, false
			}
			q.Set("skipReason", v)
		}
		if v := strings.TrimSpace(in.Get("cursor")); v != "" {
			if !pythonBotCursorRe.MatchString(v) {
				return nil, false
			}
			q.Set("cursor", v)
		}
		if !setLimit(500) {
			return nil, false
		}
	case path == pythonBotsBase+"/history":
		if !setLimit(500) {
			return nil, false
		}
	case path == pythonBotsBase+"/instruments/specs":
		if v := strings.TrimSpace(in.Get("instrument")); v != "" {
			if !pythonBotInstRe.MatchString(v) {
				return nil, false
			}
			q.Set("instrument", v)
		}
	case strings.HasSuffix(path, "/effective-config"):
		if v := strings.TrimSpace(in.Get("instrument")); v != "" {
			if !pythonBotInstRe.MatchString(v) {
				return nil, false
			}
			q.Set("instrument", v)
		}
		if v := strings.TrimSpace(in.Get("accountProfile")); v != "" {
			if !pythonBotNameRe.MatchString(v) {
				return nil, false
			}
			q.Set("accountProfile", v)
		}
	case path == pythonBotsBase+"/watch-chart":
		v := strings.TrimSpace(in.Get("instrument"))
		if !pythonBotInstRe.MatchString(v) {
			return nil, false
		}
		q.Set("instrument", v)
		if v := strings.TrimSpace(in.Get("timeframe")); v != "" {
			if !pythonBotTimeframes[v] {
				return nil, false
			}
			q.Set("timeframe", v)
		}
		if v := strings.TrimSpace(in.Get("count")); v != "" {
			n, err := strconv.Atoi(v)
			if err != nil || n < 20 || n > 500 {
				return nil, false
			}
			q.Set("count", strconv.Itoa(n))
		}
	case path == pythonBotsBase+"/chart-activity":
		if v := strings.TrimSpace(in.Get("instrument")); v != "" {
			if !pythonBotInstRe.MatchString(v) {
				return nil, false
			}
			q.Set("instrument", v)
		}
		if !setLimit(1000) {
			return nil, false
		}
	case strings.HasSuffix(path, "/config/history"), path == pythonBotsBase+"/coordination/history":
		if !setLimit(200) {
			return nil, false
		}
	case path == pythonBotsBase+"/coordination", strings.HasSuffix(path, "/config"),
		strings.Contains(path, "/instrument-settings/"), (strings.Contains(path, "/instruments/") && !strings.HasPrefix(path, pythonBotsBase+"/instruments/")), strings.HasSuffix(path, "/instrument"),
		strings.HasSuffix(path, "/config/validate"), path == pythonBotsBase+"/config/batch":
		if !pythonBotBoolParam(in, q, "dryRun") {
			return nil, false
		}
	case pythonBotDetailRe.MatchString(path):
		// Narrow the (large) detail payload: ?fields=activeConfig,runtimeState&includeSchema=false
		if v := strings.TrimSpace(in.Get("fields")); v != "" {
			if !pythonBotFieldsRe.MatchString(v) {
				return nil, false
			}
			q.Set("fields", v)
		}
		if !pythonBotBoolParam(in, q, "includeSchema") {
			return nil, false
		}
	}
	return q, true
}

// TradingPythonBotsHandler proxies the Python bot control plane of trading-engine (see docs/python-bots.md).
// Every route maps 1:1 to the same engine path; mutating calls are audited as trading.pybots.*.
func (f *Features) TradingPythonBotsHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.Trading == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
			return
		}
		rest := strings.Trim(strings.TrimPrefix(r.URL.Path, pythonBotsBase), "/")
		method, path, action, ok := pythonBotRoute(rest)
		bodyRequired := false
		if !ok {
			x, xok := pythonBotRouteX(rest)
			if !xok {
				problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
				return
			}
			allowed := false
			for _, m := range x.methods {
				if m == r.Method {
					allowed = true
				}
			}
			if !allowed {
				w.Header().Set("Allow", strings.Join(x.methods, ", "))
				problem.Write(w, r, http.StatusMethodNotAllowed, "method_not_allowed", "Method Not Allowed")
				return
			}
			method, path, action, bodyRequired, ok = r.Method, x.enginePath, x.action, x.bodyRequired, true
			if r.Method == http.MethodGet {
				action = ""
			}
			if r.Method == http.MethodDelete && x.action == "trading.pybots.instrument_settings.update" {
				action = "trading.pybots.instrument_settings.reset"
			}
		}
		if path == pythonBotsBase+"/coordination" && r.Method == http.MethodPut {
			method, action = http.MethodPut, "trading.pybots.coordination.update"
		}
		if r.Method != method {
			if path == pythonBotsBase+"/coordination" {
				w.Header().Set("Allow", "GET, PUT")
			} else {
				w.Header().Set("Allow", method)
			}
			problem.Write(w, r, http.StatusMethodNotAllowed, "method_not_allowed", "Method Not Allowed")
			return
		}
		ctx := httpctx.With(r.Context(), r, w)

		{
			q, ok := pythonBotQuery(path, r.URL.Query())
			if !ok {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid query parameter")
				return
			}
			if enc := q.Encode(); enc != "" {
				path += "?" + enc
			}
		}

		var body any
		if method != http.MethodGet {
			raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxPythonBotBodyBytes))
			trimmed := strings.TrimSpace(string(raw))
			switch {
			case err != nil:
				problem.Write(w, r, http.StatusRequestEntityTooLarge, "payload_too_large", "Python bot payload is too large")
				return
			case trimmed == "":
				// Lifecycle bodies are optional; config and coordination writes require one.
				if method == http.MethodPut || (bodyRequired && method != http.MethodDelete) {
					problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
					return
				}
				body = nil
			case !json.Valid(raw):
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
				return
			default:
				body = json.RawMessage(raw)
				if strings.HasSuffix(path, "/release-unknown-orders") {
					body = pythonBotDefaultReason(raw)
				}
			}
		}

		var out json.RawMessage
		status, err := f.Trading.ForwardJSON(ctx, method, path, body, r.Header.Get("Idempotency-Key"), &out)
		if err != nil {
			if action != "" {
				f.record(ctx, action, "failure", nil)
			}
			var up *tradingx.UpstreamProblem
			if errors.As(err, &up) {
				if pythonBotStructuredProblem(up.Raw) {
					// 422 with path/received/allowed per field: pass through untouched so the
					// caller can correct the value instead of guessing.
					w.Header().Set("Content-Type", "application/problem+json")
					w.Header().Set("Cache-Control", "no-store")
					w.WriteHeader(up.Status)
					_, _ = w.Write(up.Raw)
					return
				}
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
		if path == pythonBotsBase {
			p, _ := auth.PrincipalFrom(ctx)
			if out, err = visibleBots(p, out); err != nil {
				problem.Write(w, r, http.StatusBadGateway, "trading_unavailable", "Trading engine is unavailable")
				return
			}
		}
		if action != "" {
			meta := map[string]string{}
			if parts := strings.Split(strings.TrimPrefix(strings.SplitN(path, "?", 2)[0], pythonBotsBase+"/"), "/"); len(parts) > 0 && pythonBotIDRe.MatchString(parts[0]) {
				meta["botId"] = parts[0]
			}
			if len(meta) == 0 {
				meta = nil
			}
			f.record(ctx, action, "success", meta)
		}
		if status < 200 || status > 299 {
			status = http.StatusOK
		}
		w.Header().Set("Cache-Control", "no-store")
		writeJSON(w, status, out)
	})
}

// pythonBotStructuredProblem reports whether an upstream problem body carries a structured
// `errors` list (validation_error / invalid_config) that must reach the client intact.
func pythonBotStructuredProblem(raw json.RawMessage) bool {
	if len(raw) == 0 {
		return false
	}
	var probe struct {
		Errors []json.RawMessage `json:"errors"`
	}
	return json.Unmarshal(raw, &probe) == nil && len(probe.Errors) > 0
}
