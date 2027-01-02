package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"slices"
	"strings"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

var (
	guest      = auth.Rule{Level: auth.Public}
	member     = auth.Rule{Level: auth.Member}
	trader     = auth.Rule{Level: auth.Member, Engine: true} // on the caller's own engine
	admin      = auth.Rule{Level: auth.Admin}
	adminTrade = auth.Rule{Level: auth.Admin, Engine: true}
)

// routeRules holds the access rule of every route outside api/openapi.yaml. Everything that spends AI tokens is
// for the admin only. Notifications and events are those of the caller.
// The python-bots rules depend on the request, see botRule.
var routeRules = map[string]auth.Rule{
	"/v1/wa/":                                            admin,
	"/v1/hermes/":                                        admin,
	"POST /v1/trading/chat/stream":                       adminTrade,
	"/v1/trading/ai/":                                    admin,
	"/v1/trading/ai-router/":                             admin,
	"/v1/trading/autopilot/":                             adminTrade,
	"/v1/trading/strategies":                             adminTrade,
	"/v1/trading/strategies/":                            adminTrade,
	"/v1/trading/notifications/":                         member,
	"/v1/trading/events":                                 member,
	"/v1/trading/events/":                                member,
	"/v1/trading/events/settings":                        admin,
	"/v1/trading/instrument":                             trader,
	"/v1/trading/kill-switch/reset":                      trader,
	"/v1/trading/indicator-settings":                     trader,
	"/v1/trading/orderbook":                              trader,
	"/v1/trading/performance/":                           trader,
	"/v1/trading/accounts":                               member, // the first account is what starts an engine
	"/v1/trading/accounts/":                              member,
	"GET /v1/users/trading":                              admin,
	"GET /v1/system/health":                              admin,
	"DELETE /v1/users/{id}":                              admin,
	"POST /v1/users/{id}/bot-config/sync":                admin,
	"/v1/users/{id}/trading/":                            admin,
	"GET /v1/trading/fx":                                 member,
	"/v1/public/trading/chart":                           guest,
	"/v1/public/trading/board":                           guest,
	"/v1/trading/python-bots":                            trader,
	"/v1/trading/python-bots/":                           trader,
	"POST /v1/trading/positions/{id}/ratchet-permission": trader,

	"POST /v1/trading/positions/close-many":               trader,
	"POST /v1/trading/positions/{id}/close-by":            trader,
	"PUT /v1/trading/positions/{id}/trailing":             trader,
	"DELETE /v1/trading/positions/{id}/trailing":          trader,
	"PUT /v1/trading/positions/{id}/scale-out":            trader,
	"DELETE /v1/trading/positions/{id}/scale-out":         trader,
	"GET /v1/trading/history/orders":                      trader,
	"GET /v1/trading/journal":                             trader,
	"GET /v1/trading/journal/{id}":                        trader,
	"PUT /v1/trading/journal/{id}":                        trader,
	"PUT /v1/trading/journal/days/{day}":                  trader,
	"GET /v1/trading/instruments/{instrument}/conditions": trader,
	"GET /v1/trading/exness-account":                      trader,
	"PUT /v1/trading/exness-account/leverage":             trader,
	"PUT /v1/trading/exness-account/execution-type":       trader,
	"POST /v1/trading/exness-account/deposit":             trader,
	"GET /v1/trading/signal-report":                       trader,
	"POST /v1/trading/signal-report":                      trader,
	"DELETE /v1/trading/signal-report":                    trader,
	"GET /v1/trading/alarms":                              trader,
	"POST /v1/trading/alarms":                             trader,
	"PUT /v1/trading/alarms/margin":                       trader,
	"PUT /v1/trading/alarms/{id}":                         trader,
	"DELETE /v1/trading/alarms/{id}":                      trader,
}

// guard puts the access rule of pattern in front of h. A route without a rule stops the gateway from starting.
func (f *Features) guard(pattern string, h http.Handler) (http.Handler, error) {
	rule, ok := routeRules[pattern]
	if !ok || rule.Level == auth.Nobody {
		return nil, fmt.Errorf("route %q has no access rule", pattern)
	}
	pick := func(*http.Request) auth.Rule { return rule }
	if strings.HasPrefix(pattern, pythonBotsBase) {
		pick, h = botRule, f.botGate(h)
	}
	return f.Auth.Gate(pick, h), nil
}

// botPath splits the part of a request path after /v1/trading/python-bots.
func botPath(r *http.Request) []string {
	rest := strings.Trim(strings.TrimPrefix(r.URL.Path, pythonBotsBase), "/")
	if rest == "" {
		return nil
	}
	return strings.Split(rest, "/")
}

// memberBotReads are the engine-wide reads a user may make about their own engine.
var memberBotReads = []string{
	"audit", "capabilities", "chart-activity", "coordination", "health", "history", "instruments",
	"pause-status", "trades", "watch-chart",
}

// botRule picks the rule of a python-bots request. A user reaches single bots and plain reads. Writes that cover
// several bots at once are for the admin, because they could start a bot the user was not given.
func botRule(r *http.Request) auth.Rule {
	parts := botPath(r)
	switch {
	case len(parts) == 0:
		return trader
	case pythonBotIDRe.MatchString(parts[0]):
		if len(parts) > 1 && parts[1] == "ai-autopilot" {
			return adminTrade
		}
		return trader
	case parts[0] == "pause-all", parts[0] == auth.CustomBots:
		return trader
	case (r.Method == http.MethodGet || r.Method == http.MethodHead) && slices.Contains(memberBotReads, parts[0]):
		return trader
	}
	return adminTrade
}

// botGate refuses bots the caller was not given. The backtest stays open: it only recalculates old candles, and
// the entry recommendation that everybody gets is built on it.
func (f *Features) botGate(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		p, _ := auth.PrincipalFrom(r.Context())
		parts := botPath(r)
		if len(parts) > 0 && parts[0] == auth.CustomBots && !p.MayUseBot(auth.CustomBots) {
			problem.Write(w, r, http.StatusForbidden, "bot_not_allowed", "Impor bot belum diizinkan untuk akun Anda.")
			return
		}
		if len(parts) > 0 && pythonBotIDRe.MatchString(parts[0]) && !p.MayUseBot(parts[0]) &&
			(len(parts) != 2 || parts[1] != "backtest") {
			problem.Write(w, r, http.StatusForbidden, "bot_not_allowed", "Bot ini belum diizinkan untuk akun Anda.")
			return
		}
		next.ServeHTTP(w, r)
	})
}

// visibleBots removes the bots the caller was not given from the overview.
func visibleBots(p auth.Principal, raw json.RawMessage) (json.RawMessage, error) {
	if p.IsAdmin() {
		return raw, nil
	}
	var overview map[string]json.RawMessage
	var items []json.RawMessage
	if err := json.Unmarshal(raw, &overview); err != nil {
		return nil, err
	}
	if err := json.Unmarshal(overview["items"], &items); err != nil {
		return nil, err
	}
	kept := make([]json.RawMessage, 0, len(items))
	for _, item := range items {
		var bot struct {
			BotID string `json:"botId"`
		}
		if err := json.Unmarshal(item, &bot); err != nil {
			return nil, err
		}
		if p.MayUseBot(bot.BotID) {
			kept = append(kept, item)
		}
	}
	list, err := json.Marshal(kept)
	if err != nil {
		return nil, err
	}
	overview["items"] = list
	return json.Marshal(overview)
}
