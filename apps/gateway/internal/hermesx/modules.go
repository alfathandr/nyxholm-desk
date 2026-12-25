package hermesx

import (
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"time"
)

// Canonical grouped Nyxholm module scope IDs that a Hermes profile can be granted access to.
// Related modules are grouped together for easy management; Vault is intentionally excluded
// so zero-knowledge secrets are never exposed to AI agents.
const (
	ModuleInfra     = "infra"     // Servers, Files, Monitoring, Uptime, Backups, Domains
	ModulePlatforms = "platforms" // Cloudflare & GitHub
	ModuleMail      = "mail"      // Email (Gmail & Outlook)
	ModuleWhatsApp  = "whatsapp"  // WhatsApp sessions & chats
	ModuleWorkspace = "workspace" // Planner (Calendar, Tasks, Notes) & Projects
	ModuleBusiness  = "business"  // Revenue (Midtrans) & Dashboard Notifications
	ModuleTrading   = "trading"   // Multi-Instrument Trading Desk (XAU/USD, BTC/USD, ETH/USD, EUR/USD — Realtime Exness quote, candles, positions, orders, direct trade execution)
)

// AllModuleScopes defines the canonical order of assignable Nyxholm module groups.
var AllModuleScopes = []string{
	ModuleInfra,
	ModulePlatforms,
	ModuleMail,
	ModuleWhatsApp,
	ModuleWorkspace,
	ModuleBusiness,
	ModuleTrading,
}

var moduleLabels = map[string]string{
	ModuleInfra:     "Server & Monitoring: FULL ACCESS (Servers, SSH commands, SFTP Files, Monitoring, Services, Docker Containers, Logs, Forwards, Uptime, Backups, Domains, Runbooks)",
	ModulePlatforms: "Cloudflare & GitHub: FULL ACCESS (Cloudflare Accounts, Zones, DNS, Cache, Firewall, Workers, R2; GitHub Repos, Issues, PRs, Actions, Files, Releases)",
	ModuleMail:      "Email (Gmail & Outlook): FULL ACCESS (Inbox, Read, Search, Send, Reply, Modify Labels/Folders, Archive, Trash/Delete, Drafts, Outbox, Snooze, Settings)",
	ModuleWhatsApp:  "WhatsApp: FULL ACCESS (Sessions, Chats, Messages, Send/Reply/React/Delete, Groups, Contacts, Labels via OpenWA)",
	ModuleWorkspace: "Planner & Proyek: FULL ACCESS (Google Calendar Events/Calendars, Google Tasks/Lists, Google Drive Notes/Projects/Files, Contacts, Planner)",
	ModuleBusiness:  "Revenue & Notifikasi: FULL ACCESS (Midtrans Revenue Summary, Orders, Sync, Connection; Dashboard Notifications Read/List/Settings)",
	ModuleTrading:   "Trading Desk (XAU/USD, BTC/USD, ETH/USD, EUR/USD): FULL ACCESS (Switch Active Instrument, Live Exness Bid/Ask/Spread & Candles, Account Balance/Equity/Margin/Drawdown, Open/Close Positions, Place/Modify/Cancel Limit/Stop/SL-TP Orders, History, Risk Limits, Demo Profile, Bot & Proposals)",
}

const (
	maxModuleSnapshotBytes  = 6000
	maxRecentActionsPerProf = 8
	maxAutoModuleRounds     = 6
	maxActionsPerRound      = 6
)

type recentModuleAction struct {
	At      time.Time
	Module  string
	Action  string
	Summary string
	OK      bool
}

// ModuleCallerAuth carries the authenticated owner's HTTP credentials from the initiating request
// so scoped internal module dispatches execute through Nyxholm's real handlers and audit trail.
type ModuleCallerAuth struct {
	Authorization string
	CfAccessJWT   string
	StepUpToken   string
}

type moduleCallerAuthKey struct{}

// WithModuleCallerAuth attaches the owner's request auth snapshot to ctx for scoped module dispatch.
func WithModuleCallerAuth(ctx context.Context, auth ModuleCallerAuth) context.Context {
	return context.WithValue(ctx, moduleCallerAuthKey{}, auth)
}

// ModuleCallerAuthFromContext retrieves the owner's request auth snapshot from ctx.
func ModuleCallerAuthFromContext(ctx context.Context) ModuleCallerAuth {
	if v, ok := ctx.Value(moduleCallerAuthKey{}).(ModuleCallerAuth); ok {
		return v
	}
	return ModuleCallerAuth{}
}

// NormalizeModules deduplicates, validates, and orders module scope IDs canonically.
func NormalizeModules(in []string) ([]string, error) {
	if len(in) == 0 {
		return []string{}, nil
	}
	seen := make(map[string]bool, len(in))
	for _, raw := range in {
		id := strings.ToLower(strings.TrimSpace(raw))
		if id == "" {
			continue
		}
		if _, ok := moduleLabels[id]; !ok {
			return nil, ErrBadConfig
		}
		seen[id] = true
	}
	out := make([]string, 0, len(seen))
	for _, id := range AllModuleScopes {
		if seen[id] {
			out = append(out, id)
		}
	}
	return out, nil
}

func decodeModulesJSON(raw string) []string {
	if strings.TrimSpace(raw) == "" {
		return []string{}
	}
	var list []string
	if json.Unmarshal([]byte(raw), &list) != nil {
		return []string{}
	}
	norm, err := NormalizeModules(list)
	if err != nil {
		return []string{}
	}
	return norm
}

func encodeModulesJSON(modules []string) string {
	norm, err := NormalizeModules(modules)
	if err != nil || len(norm) == 0 {
		return "[]"
	}
	b, _ := json.Marshal(norm)
	return string(b)
}

// HasModule reports whether a profile's granted module scopes include scopeID.
func HasModule(modules []string, scopeID string) bool {
	return slices.Contains(modules, strings.ToLower(strings.TrimSpace(scopeID)))
}

// ModuleActionRequest is an allowlisted Nyxholm module action triggered for a Hermes profile.
type ModuleActionRequest struct {
	Module string         `json:"module"`
	Action string         `json:"action"`
	Title  string         `json:"title,omitempty"`
	Params map[string]any `json:"params,omitempty"`
}

// ModuleActionResult is returned after executing a scoped Nyxholm module action.
type ModuleActionResult struct {
	OK      bool   `json:"ok"`
	Module  string `json:"module"`
	Action  string `json:"action"`
	Summary string `json:"summary"`
	Data    any    `json:"data,omitempty"`
}

// ModuleBridge lets hermesx read live snapshots and execute full scoped actions strictly within
// the Nyxholm modules granted to a specific Hermes profile.
type ModuleBridge interface {
	Snapshot(ctx context.Context, scopes []string) string
	Execute(ctx context.Context, scopes []string, req ModuleActionRequest) (ModuleActionResult, error)
}

// UpdateModules updates the Nyxholm module access scopes assigned to a Hermes profile.
func (s *Service) UpdateModules(ctx context.Context, id string, modules []string) (Profile, error) {
	norm, err := NormalizeModules(modules)
	if err != nil {
		return Profile{}, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	res, err := s.DB.ExecContext(ctx, `UPDATE hermes_profiles SET modules_json=? WHERE id=?`, encodeModulesJSON(norm), id)
	if err != nil {
		return Profile{}, err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return Profile{}, ErrNotFound
	}
	return s.Get(ctx, id)
}

func (s *Service) recordModuleAction(profileID string, res ModuleActionResult) {
	s.actionMu.Lock()
	defer s.actionMu.Unlock()
	if s.recentActions == nil {
		s.recentActions = make(map[string][]recentModuleAction)
	}
	entry := recentModuleAction{
		At:      s.Now(),
		Module:  res.Module,
		Action:  res.Action,
		Summary: strings.TrimSpace(res.Summary),
		OK:      res.OK,
	}
	list := append(s.recentActions[profileID], entry)
	if len(list) > maxRecentActionsPerProf {
		list = list[len(list)-maxRecentActionsPerProf:]
	}
	s.recentActions[profileID] = list
}

func (s *Service) recentModuleActions(profileID string, allowed []string) []recentModuleAction {
	s.actionMu.Lock()
	defer s.actionMu.Unlock()
	src := s.recentActions[profileID]
	if len(src) == 0 {
		return nil
	}
	out := make([]recentModuleAction, 0, len(src))
	for _, a := range src {
		if HasModule(allowed, a.Module) {
			out = append(out, a)
		}
	}
	return out
}

// ExecuteModuleAction verifies the profile has been granted access to req.Module and runs the action.
func (s *Service) ExecuteModuleAction(ctx context.Context, profileID string, req ModuleActionRequest) (ModuleActionResult, error) {
	p, err := s.Get(ctx, profileID)
	if err != nil {
		return ModuleActionResult{}, err
	}
	req.Module = strings.ToLower(strings.TrimSpace(req.Module))
	req.Action = strings.ToLower(strings.TrimSpace(req.Action))
	if req.Module == "" || req.Action == "" {
		return ModuleActionResult{}, ErrBadConfig
	}
	if !HasModule(p.Modules, req.Module) {
		if s.OnModuleAction != nil {
			s.OnModuleAction(ctx, profileID, req, ModuleActionResult{OK: false, Module: req.Module, Action: req.Action}, ErrNotAllowed)
		}
		return ModuleActionResult{}, ErrNotAllowed
	}
	if s.Modules == nil {
		return ModuleActionResult{}, ErrUpstream
	}
	res, err := s.Modules.Execute(ctx, p.Modules, req)
	if s.OnModuleAction != nil {
		s.OnModuleAction(ctx, profileID, req, res, err)
	}
	if err == nil {
		s.recordModuleAction(profileID, res)
	}
	return res, err
}

func truncateUTF8(s string, maxBytes int) string {
	if len(s) <= maxBytes {
		return s
	}
	out := s[:maxBytes]
	if idx := strings.LastIndex(out, "\n"); idx > maxBytes/2 {
		out = out[:idx]
	}
	return out + "\n...(truncated)"
}

var (
	actionStripRe = regexp.MustCompile("(?is)<hermes-artifact\\b[^>]*>.*?</hermes-artifact>|" + "```.*?```")
	actionTagRe   = regexp.MustCompile(`(?is)<nyxholm-action>([\s\S]*?)</nyxholm-action>`)
)

// extractModuleActions parses `<nyxholm-action>{...}</nyxholm-action>` directives from an assistant reply,
// ignoring fenced code blocks and artifact bodies so documentation examples never auto-execute.
func extractModuleActions(text string) []ModuleActionRequest {
	if !strings.Contains(strings.ToLower(text), "<nyxholm-action>") {
		return nil
	}
	clean := actionStripRe.ReplaceAllString(text, " ")
	matches := actionTagRe.FindAllStringSubmatch(clean, maxActionsPerRound)
	if len(matches) == 0 {
		return nil
	}
	out := make([]ModuleActionRequest, 0, len(matches))
	for _, m := range matches {
		if len(m) < 2 {
			continue
		}
		var req ModuleActionRequest
		if json.Unmarshal([]byte(strings.TrimSpace(m[1])), &req) != nil {
			continue
		}
		req.Module = strings.ToLower(strings.TrimSpace(req.Module))
		req.Action = strings.ToLower(strings.TrimSpace(req.Action))
		req.Title = strings.TrimSpace(req.Title)
		if req.Module == "" || req.Action == "" {
			continue
		}
		if req.Title == "" {
			req.Title = req.Module + ": " + req.Action
		}
		out = append(out, req)
	}
	return out
}

func writeAuthorizedActionCatalog(b *strings.Builder, modules []string) {
	b.WriteString("FULL ACCESS EXECUTION FORMAT:\n")
	b.WriteString("Emit `<nyxholm-action>{\"module\":\"<scope>\",\"action\":\"api\",\"title\":\"<short label>\",\"params\":{\"method\":\"GET|POST|PUT|PATCH|DELETE\",\"path\":\"/v1/...\",\"query\":\"optional\",\"body\":{...}}}</nyxholm-action>` (or a shorthand action below).\n")
	b.WriteString("IMPORTANT: AUTOMATIC EXECUTION: When you emit `<nyxholm-action>` in your reply, Nyxholm Gateway IMMEDIATELY executes it on your behalf and feeds the live JSON result back to you automatically so you can inspect, chain follow-up steps (create/update/delete/restart/run command/send), and complete the user's request end-to-end! Once all work is finished, write your final answer to the user WITHOUT any `<nyxholm-action>` tags.\n")
	b.WriteString("Available FULL endpoints & shorthands for your authorized modules:\n")
	if HasModule(modules, ModuleInfra) {
		b.WriteString("- `infra` (FULL Server, SSH, SFTP, Monitoring, Forwards, Uptime, Domains, Backups, Runbooks):\n")
		b.WriteString("  * Universal `api`: ANY `GET|POST|PUT|PATCH|DELETE` on `/v1/monitor/hosts`, `/v1/monitor/hosts/{id}`, `/v1/monitor/hosts/{id}/metrics`, `/v1/monitor/hosts/{id}/services`, `/v1/monitor/hosts/{id}/services/{name}/{start|stop|restart|enable|disable}`, `/v1/monitor/hosts/{id}/containers`, `/v1/monitor/hosts/{id}/containers/{cid}/{start|stop|restart}`, `/v1/monitor/hosts/{id}/logs?kind=service|container&name=...&lines=100`, `/v1/monitor/hosts/{id}/alerts`, `/v1/ssh/test`, `/v1/ssh/snippets/run` (body `{\"hosts\":[...],\"command\":\"...\"}`), `/v1/ssh/sessions`, `/v1/ssh/logs`, `/v1/sftp/connections`, `/v1/sftp/{conn}/{list|stat|mkdir|rename|remove|chmod|chown|symlink|read|write|zip}`, `/v1/sftp/r2/list`, `/v1/sftp/transfers`, `/v1/sftp/sync/{plan|run}`, `/v1/forwards`, `/v1/forwards/{id}`, `/v1/forwards/{id}/{start|stop}`, `/v1/uptime/monitors`, `/v1/uptime/monitors/{id}`, `/v1/uptime/monitors/{id}/checks`, `/v1/uptime/incidents`, `/v1/domains/expiry`, `/v1/domains/expiry/{domain}`, `/v1/backups/sources`, `/v1/backups/sources/{id}`, `/v1/runbook/runs`\n")
		b.WriteString("  * Shorthands: `list_status` (`{}`), `check_uptime` (`{\"monitorId\":\"optional\"}`), `service_action` (`{\"hostId\":\"...\",\"service\":\"nginx\",\"action\":\"start|stop|restart|enable|disable\"}`), `container_action` (`{\"hostId\":\"...\",\"containerId\":\"...\",\"action\":\"start|stop|restart\"}`), `host_logs` (`{\"hostId\":\"...\",\"kind\":\"service|container\",\"name\":\"...\",\"lines\":100}`)\n")
	}
	if HasModule(modules, ModulePlatforms) {
		b.WriteString("- `platforms` (FULL Cloudflare & GitHub API):\n")
		b.WriteString("  * Universal `api`: ANY `GET|POST|PUT|PATCH|DELETE` on `/v1/cloudflare/accounts`, `/v1/cloudflare/{accountId}/api/{cfPath}` (zones, dns_records, purge_cache, firewall, workers, settings, etc.), `/v1/cloudflare/{accountId}/r2/...`, `/v1/github/tokens`, `/v1/github/watch/{tokenId}`, `/v1/github/{tokenId}/api/{ghPath}` (repos, issues, pulls, comments, actions/runs, workflows, branches, contents, releases)\n")
		b.WriteString("  * Shorthands: `cf_api` (`{\"accountId\":\"optional\",\"method\":\"GET|POST|PUT|PATCH|DELETE\",\"path\":\"/zones/...\",\"query\":\"optional\",\"body\":{...}}`), `gh_api` (`{\"tokenId\":\"optional\",\"method\":\"GET|POST|PUT|PATCH|DELETE\",\"path\":\"/repos/...\",\"query\":\"optional\",\"body\":{...}}`), `cf_list_zones`, `cf_purge_cache`, `gh_list_runs`, `gh_create_issue`\n")
	}
	if HasModule(modules, ModuleMail) {
		b.WriteString("- `mail` (FULL Gmail & Outlook Email):\n")
		b.WriteString("  * Universal `api`: ANY `GET|POST|PUT|PATCH|DELETE` on `/v1/google/{accountId}/gmail/{gmailPath}` (messages, threads, drafts, labels, send, modify, trash, delete), `/v1/mail/outlook/{accountId}/...` (threads, messages, send, reply, folders, delete), `/v1/mail/outbox`, `/v1/mail/snooze`, `/v1/mail/settings`\n")
		b.WriteString("  * Shorthands: `gmail_api` (`{\"accountId\":\"optional\",\"method\":\"...\",\"path\":\"/users/me/...\",\"query\":\"optional\",\"body\":{...}}`), `outlook_api` (`{\"accountId\":\"optional\",\"method\":\"...\",\"path\":\"/...\",\"query\":\"optional\",\"body\":{...}}`), `mail_list_inbox`, `mail_send`\n")
	}
	if HasModule(modules, ModuleWhatsApp) {
		b.WriteString("- `whatsapp` (FULL OpenWA WhatsApp):\n")
		b.WriteString("  * Universal `api`: ANY `GET|POST|PUT|PATCH|DELETE` on `/v1/wa/connection`, `/v1/wa/api/...` (sessions, chats, chats/{chatId}/messages, messages/send, groups, contacts, labels, etc.)\n")
		b.WriteString("  * Shorthands: `wa_api` (`{\"method\":\"GET|POST|PUT|PATCH|DELETE\",\"path\":\"/api/...\",\"query\":\"optional\",\"body\":{...}}`), `wa_list_chats`, `wa_send_message`\n")
	}
	if HasModule(modules, ModuleWorkspace) {
		b.WriteString("- `workspace` (FULL Google Calendar, Tasks, Drive/Notes/Projects & Contacts):\n")
		b.WriteString("  * Universal `api`: ANY `GET|POST|PUT|PATCH|DELETE` on `/v1/google/primary/calendar/...`, `/v1/google/primary/tasks/...`, `/v1/google/primary/drive/...`, `/v1/google/primary/people/...`, `POST /v1/planner/watch`\n")
		b.WriteString("  * Shorthands: `google_api` (`{\"account\":\"primary\",\"product\":\"calendar|tasks|drive|people\",\"method\":\"...\",\"path\":\"/...\",\"query\":\"optional\",\"body\":{...}}`), `planner_create_task`, `planner_create_event`\n")
	}
	if HasModule(modules, ModuleBusiness) {
		b.WriteString("- `business` (FULL Midtrans Revenue & Dashboard Notifications):\n")
		b.WriteString("  * Universal `api`: ANY `GET|POST|PUT` on `/v1/revenue/summary`, `/v1/revenue/orders`, `/v1/revenue/sync`, `/v1/revenue/connection`, `/v1/revenue/connection/test`, `/v1/notifications`, `/v1/notifications/read`, `/v1/notifications/settings`\n")
		b.WriteString("  * Shorthands: `revenue_summary` (`{\"days\":30}`), `revenue_orders` (`{\"limit\":30}`), `revenue_sync` (`{}`), `notifications_list` (`{\"limit\":20,\"unread\":false}`), `notifications_mark_read` (`{\"id\":\"optional\"}`)\n")
	}
	if HasModule(modules, ModuleTrading) {
		b.WriteString("- `trading` (FULL Multi-Instrument Trading Desk: XAU/USD, BTC/USD, ETH/USD, EUR/USD: Realtime Prices, Analysis, Always-On AI Autopilot & Direct Execution guarded by Hard Risk Guard):\n")
		b.WriteString("  * Universal `api`: ANY `GET|POST|PUT|PATCH|DELETE` on `/v1/trading/status`, `PUT /v1/trading/instrument` (body `{\"instrument\":\"XAUUSD|BTCUSD|ETHUSD|EURUSD\"}`), `/v1/trading/account`, `/v1/trading/candles?timeframe=M1|M5|M15|H1|H4&count=200`, `/v1/trading/positions`, `/v1/trading/positions/{id}`, `/v1/trading/orders`, `/v1/trading/orders/{id}`, `/v1/trading/history?limit=50`, `/v1/trading/risk-limits`, `/v1/trading/demo/profile`, `/v1/trading/demo/reset`, `/v1/trading/autopilot/state`, `/v1/trading/autopilot/start`, `/v1/trading/autopilot/stop`, `/v1/trading/autopilot/run-now`, `/v1/trading/kill-switch`, gateway-served `/v1/trading/events`, `/v1/trading/accounts` (masked), `/v1/trading/ai-router/config`, `/v1/trading/notifications/recipients`, `/v1/trading/strategies` (4-layer strategy source of truth; `POST /v1/trading/strategies/import` body `{\"scope\":\"general|profile\",\"profileKey\":\"standard_cent|standard|pro|raw_spread|zero\",\"markdown\":\"...\"}`, one document per call), `/v1/trading/python-bots` (3 deterministic Python bots `mm_hunter|hyper_scalper|trend_runner`, separate from AI Autopilot: `GET /v1/trading/python-bots` summary, `GET /v1/trading/python-bots/{botId}` detail+configSchema, `POST /v1/trading/python-bots/{botId}/start` body `{\"executionMode\":\"shadow|demo_sim|live\",\"confirmLive\":false}`, `POST .../{botId}/stop|pause|resume|reset-cooldown|close-positions|run-once`, `PUT /v1/trading/python-bots/{botId}/config` body `{\"updatedBy\":\"hermes\",\"reason\":\"...\",\"config\":{partial},\"replace\":false}` (hot reload, 422 when out of schema/Hard Risk Guard), `GET .../{botId}/config/history?limit=50`, `POST .../{botId}/config/rollback` body `{\"revision\":3,\"updatedBy\":\"hermes\",\"reason\":\"...\"}`, `GET|PUT /v1/trading/python-bots/coordination` (`?dryRun=true`; GET returns configSchema with valid values, e.g. `oppositeDirectionPolicy` block_same_symbol|allow_different_bot|allow_independent|priority_wins; PUT returns config+revision+diff), `GET .../coordination/history`, `POST .../coordination/rollback` body `{\"revision\":2}`, `GET /v1/trading/python-bots/capabilities`, `GET .../{botId}/config/schema`, `PUT .../{botId}/config/validate` (dry run, same body as PUT config), `PUT .../{botId}/config?dryRun=true`, `POST .../config/batch?dryRun=` body `{\"items\":[{\"botId\":\"mm_hunter\",\"config\":{partial}}],\"reason\":\"...\"}` (atomic), `POST .../reset-daily-state-all` body `{\"reason\":\"...\"}`, `GET .../{botId}?fields=activeConfig,runtimeState&includeSchema=false` (use to avoid truncated reads); 422 bodies carry `errors[{path,received,allowed,message}]`; hyper_scalper `strategy.requireHtfAlignment|htfAlignmentMode(strict|prefer|off)|htfAlignmentTimeframe|htfDirectionMethod`; `management.slMode|tpMode(atr|fixed_price|fixed_usd)`, `noTpRunner`, `useBuiltInManagement`, `risk.fixedLot`; requireSL/allowPendingOrders/confirmLive cannot be loosened, `POST /v1/trading/python-bots/pause-all` body `{\"reason\":\"...\"}`, `GET /v1/trading/python-bots/audit?botId=&instrument=&eventType=&limit=100&since=`, `GET /v1/trading/python-bots/telemetry?botId=&mode=shadow|demo_sim|live&window=24h|7d|30d`, `GET /v1/trading/python-bots/chart-activity?instrument=&limit=200`; never touches AI Autopilot or manual positions; live needs `confirmLive:true`). More python-bots endpoints: `GET .../trades?botId=&mode=&since=&until=&limit=&cursor=`, `GET .../telemetry?breakdown=true&minSample=20&since=&until=` (session/hourWib/regime/direction/exitReason/skipReason), `GET .../audit?skipReason=&until=&cursor=`, `GET .../audit/summary?window=24h`, `GET .../blocked-signals` (whatIfBlocked, hypothetical), `GET .../health`, `GET .../quote-stats`, `GET .../instruments/specs`, `GET .../history` (all bots), `GET .../coordination/exposure`, `GET .../pause-status`, `POST .../resume-all` body `{\"confirm\":true,\"reason\":\"...\",\"confirmLive\":false}`, `GET .../{botId}/effective-config?instrument=&accountProfile=`, `GET|POST|DELETE .../blackouts`, `GET|POST .../presets`, `POST .../presets/{name}/apply`, `DELETE .../presets/{name}`, `GET|POST .../{botId}/experiments` (shadow compare, max 5 running), `POST .../{botId}/experiments/{id}/stop`, `POST .../{botId}/backtest` (M1 replay, max 1000 bars, assumed spread, hypothetical, writes nothing), `GET .../mandates`, `GET .../mandates/{id}`, `POST .../mandates/{id}/pause`, `POST .../mandates/pause-all`. Tuning mandates are OWNER-ONLY to create/extend/resume/revoke or change policy (you get 403 owner_only); you may only read and pause. When a mandate is issued to you, send `\"mandateId\":\"...\"` in config/coordination/batch/rollback/preset-apply bodies; out-of-bounds changes return 403 `mandate_violation`. Loosening live risk (maxDailyLossUsd up, daily halt off, riskPerTradeUsd/maxLot/maxOpenPositions up) needs `confirmLive:true` plus a reason. `PUT config` ignores `enabled`/`executionMode` (use start/stop). Timestamps are UTC (+00:00) with a `...Wib` companion; sessions accept weekday prefixes like \"Mon-Fri 13:00-23:30\"; `filters.blackoutWindowsWib`, `accountKey` supported.\n")
		b.WriteString("  * Trading page coverage (all via `api`; every setting field is OPTIONAL, empty/omitted = keep current or default; `reason`/`updatedBy` optional; values you send are still range checked): `GET|PUT /v1/trading/risk-limits` (`?instrument=`, sparse body ok, per-instrument under `instruments`), `GET|PUT /v1/trading/demo/profile`, `POST /v1/trading/demo/reset`, `GET /v1/trading/autopilot/state|config|journal|history-view`, `PUT .../autopilot/config` (sparse), `POST .../autopilot/start|stop|run-now|reset-analysis|reevaluate-now|halt-reset|override`, `GET|PUT /v1/trading/ai-router/config` (body `{\"preset\":\"...\",\"roles\":{partial}}`, `{}` = default), `POST .../ai-router/test|validate-model|reset-quota`, `GET .../ai-router/hermes-models`, `GET|PUT /v1/trading/notifications/config`, `GET|POST /v1/trading/notifications/recipients`, `PUT|DELETE .../recipients/{id}`, `PUT .../recipients/{id}/enabled`, `POST .../recipients/{id}/test`, `GET .../notifications/preview?category=`, `GET|PUT /v1/trading/indicator-settings`, `GET /v1/trading/orderbook`, `GET /v1/trading/performance/summary`, `GET /v1/trading/season/archives`, `POST .../season/reset`, `GET /v1/trading/strategies/preview?profileKey=&instrument=`, `PUT .../strategies/general`, `PUT .../strategies/profiles/{profileKey}`, `POST .../strategies/proposals/{id}/accept|reject`, research: `GET /v1/trading/journal[/{date}]`, `POST .../journal/generate`, `GET /v1/trading/hypotheses?status=`, `POST .../hypotheses/{id}/propose|accept|retire|attach-backtest`, `GET|POST /v1/trading/playbook`, `DELETE .../playbook/{id}`; (all research/journal accept `?accountKey=`). Backtest Lab: `GET /v1/trading/backtest/reports?limit=`, `GET .../backtest/reports/{runId}`, `POST .../backtest/runs` (create run; async, poll reports/{runId}), `POST .../runs/{runId}/cancel`, `POST .../backtest/compare` body `{\"a\":\"runId\",\"b\":\"runId\"}`, `POST .../backtest/replay/{runId}/control`, `GET .../backtest/data-coverage?symbol=`, `GET .../backtest/candles?symbol=&timeframe=&from=&to=`, `POST .../backtest/diagnostic`. Accounts are always masked (`GET /v1/trading/accounts`, `POST .../accounts/{id}/activate|test`); broker credentials, `/v1/trading/ai/*` (AI keys), `/v1/trading/mcp/*` (MCP token admin, owner-only), ws and chat are NOT reachable by you.\n")
		b.WriteString("  * Python bot additions: summary/detail items carry `todayRealizedPnlUsd`, `monthRealizedPnlUsd`, `monthTrades`, `monthStartAtWib` (month PnL, WIB calendar month). Instrument per bot: `PUT /v1/trading/python-bots/{botId}/instrument` body `{\"instrument\":\"XAUUSD\",\"reason\":\"optional\",\"confirmLive\":false,\"mandateId\":\"optional\"}` (`?dryRun=true`). Per-instrument settings (layers base < accountProfileOverrides < instrumentOverrides): `GET .../{botId}/instrument-settings`, `PUT .../{botId}/instrument-settings/{instrument}` body `{\"config\":{partial},\"reason\":\"optional\"}` (`?dryRun=true`; a null value removes that override), `DELETE .../{botId}/instrument-settings/{instrument}` (reset to defaults, body optional). Toggle per instrument (bot automatically executes in demo_sim and live on every enabled instrument that has a broker symbol, spec, and live stream): `PUT .../{botId}/instruments/{instrument}` body `{\"enabled\":true,\"reason\":\"optional\",\"confirmLive\":false,\"mandateId\":\"optional\"}` (`?dryRun=true`). Position limits are counted per instrument by default (config `GET .../live-multi-instrument` shows live readiness per symbol, `strategy.reverseSignal` (bool, default false, per bot: balik arah sinyal entry, jarak SL/TP tetap sama; pyramid trend_runner nonaktif saat aktif), `risk.positionLimitScope` per_instrument|all_instruments). Bot backtest uses the bot's own settings: `POST .../{botId}/backtest` body `{\"config\":{partial override, optional},\"replace\":false,\"instrument\":\"XAUUSD\",\"fromTs\":\"optional\",\"toTs\":\"optional\",\"assumedSpread\":0.3,\"maxHoldMinutes\":240}` (empty config = the bot's current effective settings). Compare bots/settings by running several backtests then `POST /v1/trading/backtest/compare`.\n")
		b.WriteString("  * AI Autopilot on a Python bot (watches that bot's open positions): `aiAutopilot` on the bot object shows enabled, blockedBy, lastError. `PUT /v1/trading/python-bots/{botId}/ai-autopilot` is owner-only and refused for you with 403 `owner_only`: ask the user to flip the toggle on the bot card.\n")
		b.WriteString("  * Shorthands (ALWAYS include valid `stopLoss` when `requireStopLoss` is active; omit `instrument` to use the active instrument):\n")
		b.WriteString("    - `trading_snapshot` (`{\"timeframe\":\"M1|M5|M15|H1|H4\",\"candles\":30}`): fetch live Bid/Ask/spread, account KPIs, positions, orders, autopilot status, risk limits & latest candles\n")
		b.WriteString("    - `trading_open_position` (`{\"side\":\"buy|sell\",\"volume\":\"0.01\",\"stopLoss\":\"...\",\"takeProfit\":\"...\",\"comment\":\"optional\"}`): execute market Buy/Sell immediately\n")
		b.WriteString("    - `trading_close_position` (`{\"positionId\":\"...\",\"volume\":\"optional >=0.01\"}`): close open position\n")
		b.WriteString("    - `trading_place_order` (`{\"orderType\":\"limit|stop|sltp\",\"side\":\"buy|sell\",\"volume\":\"0.01\",\"price\":\"...\",\"stopLoss\":\"...\",\"takeProfit\":\"...\",\"positionId\":\"for sltp\"}`): place pending limit/stop or SL/TP order\n")
		b.WriteString("    - `trading_modify_sltp` (`{\"positionId\":\"...\",\"stopLoss\":\"...\",\"takeProfit\":\"...\"}`): set or update Stop Loss & Take Profit (supports BE+ & SL+ profit lock)\n")
		b.WriteString("    - `trading_cancel_order` (`{\"orderId\":\"...\"}`): cancel pending order\n")
		b.WriteString("    - `trading_autopilot_control` (`{\"action\":\"start|stop|run_now|config\",\"intervalSeconds\":60,\"activePositionIntervalSeconds\":15,\"fastProfitGuard\":true,\"strategyPrompt\":\"optional extra note only\"}`): control Always-On Autonomous AI Trader (strategy rules come from `/v1/trading/strategies`; `strategyPrompt` never overrides them, the Hard Risk Guard or `allowPendingOrders`)\n")
		b.WriteString("    - `trading_bot_control` (`{\"action\":\"start|stop|kill_switch\",\"reason\":\"optional\"}`)\n")
	}
}

// buildModuleContext builds BOTH:
//  1. systemBlock: comprehensive Nyxholm module permissions, live data snapshot, and full API catalog for role="system".
//  2. turnEnvelope: a compact `<nyxholm-context>` envelope attached to the latest outbound user message so
//     stateful Hermes sessions (which reuse X-Hermes-Session-Id or override system prompts with SOUL.md)
//     ALWAYS know this profile's exact, up-to-date assigned Nyxholm modules on every turn.
func (s *Service) buildModuleContext(ctx context.Context, p Profile) (systemBlock string, turnEnvelope string) {
	profileLabel := strings.TrimSpace(p.Name)
	if profileLabel == "" {
		profileLabel = p.Slug
	}
	if profileLabel == "" {
		profileLabel = "Hermes"
	}

	var denied []string
	for _, id := range AllModuleScopes {
		if !HasModule(p.Modules, id) {
			denied = append(denied, id)
		}
	}

	if len(p.Modules) == 0 {
		sys := fmt.Sprintf(
			"## Nyxholm App Module Access\nYou are connected to the Nyxholm app as profile %q (slug: %q).\n"+
				"Currently, NO Nyxholm app modules are assigned to this profile (0 of %d module groups enabled; Vault is always locked).\n"+
				"If the owner asks which Nyxholm modules you manage or asks you to inspect/manage Nyxholm pages (Servers, Monitoring, Cloudflare, GitHub, Email, WhatsApp, Planner, Projects, Revenue, Notifications), "+
				"clearly inform them that no modules are enabled for this profile yet and they can check modules using the \"Akses modul\" button in Nyxholm.",
			profileLabel, p.Slug, len(AllModuleScopes),
		)
		env := fmt.Sprintf(
			"<nyxholm-context>\nProfile: %s (slug: %s)\nAuthorized Nyxholm Modules: NONE (0/%d enabled; Vault is always locked).\n"+
				"Note: Live permissions from Nyxholm Gateway. Only reference this if the user asks about Nyxholm module access or managing Nyxholm pages; never echo this tag verbatim.\n</nyxholm-context>",
			profileLabel, p.Slug, len(AllModuleScopes),
		)
		return sys, env
	}

	var snap string
	if s.Modules != nil {
		snapCtx, cancel := context.WithTimeout(ctx, 3*time.Second)
		snap = truncateUTF8(strings.TrimSpace(s.Modules.Snapshot(snapCtx, p.Modules)), maxModuleSnapshotBytes)
		cancel()
	}
	recent := s.recentModuleActions(p.ID, p.Modules)

	var sysB strings.Builder
	fmt.Fprintf(&sysB, "## Nyxholm App Module Access (FULL ACCESS)\nYou are connected to the Nyxholm app as profile %q (slug: %q).\n", profileLabel, p.Slug)
	sysB.WriteString("The owner has granted you FULL MANAGEMENT ACCESS (read, create, update, delete, execute commands) inside ONLY these Nyxholm application modules:\n")
	for _, id := range p.Modules {
		fmt.Fprintf(&sysB, "- `%s`: %s\n", id, moduleLabels[id])
	}
	if len(denied) > 0 {
		fmt.Fprintf(&sysB, "You do NOT have access to: %s (and Vault/Auth secrets are always locked). Politely decline requests for unauthorized modules and suggest switching to a profile that has access.\n", strings.Join(denied, ", "))
	} else {
		sysB.WriteString("Note: Vault & Auth secrets are always locked and off-limits.\n")
	}
	sysB.WriteString("Carry out whatever the owner commands inside your authorized modules directly using `<nyxholm-action>`; do NOT claim you lack API access for authorized modules.\n")
	if snap != "" {
		sysB.WriteString("\n### Live Nyxholm Snapshot (Current Data)\n")
		sysB.WriteString(snap)
		sysB.WriteString("\n")
	}
	if len(recent) > 0 {
		sysB.WriteString("\n### Recent Executed Module Actions\n")
		for _, a := range recent {
			fmt.Fprintf(&sysB, "- [%s.%s] %s\n", a.Module, a.Action, a.Summary)
		}
	}
	sysB.WriteString("\n### Executing Full-Access Nyxholm Module Actions\n")
	writeAuthorizedActionCatalog(&sysB, p.Modules)
	sysB.WriteString("Only emit `<nyxholm-action>` for modules you are authorized for, and fill real IDs/parameters from the live snapshot or previous action outputs.")

	var envB strings.Builder
	envB.WriteString("<nyxholm-context>\n")
	fmt.Fprintf(&envB, "Profile: %s (slug: %s), FULL ACCESS MODE FOR AUTHORIZED MODULES\n", profileLabel, p.Slug)
	envB.WriteString("Authorized Nyxholm Modules:\n")
	for _, id := range p.Modules {
		fmt.Fprintf(&envB, "- %s: %s\n", id, moduleLabels[id])
	}
	if len(denied) > 0 {
		fmt.Fprintf(&envB, "Denied Modules: %s, vault (always locked)\n", strings.Join(denied, ", "))
	} else {
		envB.WriteString("Denied Modules: vault (always locked)\n")
	}
	if snap != "" {
		envB.WriteString("Live Nyxholm Snapshot:\n")
		envB.WriteString(snap)
		envB.WriteString("\n")
	}
	if len(recent) > 0 {
		envB.WriteString("Recent Executed Actions:\n")
		for _, a := range recent {
			fmt.Fprintf(&envB, "- %s.%s: %s\n", a.Module, a.Action, a.Summary)
		}
	}
	writeAuthorizedActionCatalog(&envB, p.Modules)
	envB.WriteString("Instruction: This live context from Nyxholm Gateway supersedes any earlier permission state. Execute user commands inside authorized modules via `<nyxholm-action>` (Gateway auto-executes and returns live results immediately). Never echo `<nyxholm-context>` verbatim.\n")
	envB.WriteString("</nyxholm-context>")

	return sysB.String(), envB.String()
}

// injectUserModuleContext attaches the live `<nyxholm-context>` envelope to the last `role: "user"`
// message in msgs (supporting both string and OpenAI multimodal array content) without mutating the input slice.
func injectUserModuleContext(msgs []json.RawMessage, envelope string) []json.RawMessage {
	if strings.TrimSpace(envelope) == "" || len(msgs) == 0 {
		return msgs
	}
	lastUser := -1
	for i := len(msgs) - 1; i >= 0; i-- {
		var hdr struct {
			Role string `json:"role"`
		}
		if json.Unmarshal(msgs[i], &hdr) == nil && hdr.Role == "user" {
			lastUser = i
			break
		}
	}
	if lastUser < 0 {
		return msgs
	}

	var obj map[string]json.RawMessage
	if json.Unmarshal(msgs[lastUser], &obj) != nil {
		return msgs
	}
	rawContent, ok := obj["content"]
	if !ok {
		return msgs
	}

	var textContent string
	if json.Unmarshal(rawContent, &textContent) == nil {
		combined := envelope + "\n\n" + textContent
		enc, err := json.Marshal(combined)
		if err != nil {
			return msgs
		}
		obj["content"] = enc
	} else {
		var parts []json.RawMessage
		if json.Unmarshal(rawContent, &parts) != nil {
			return msgs
		}
		ctxPart, err := json.Marshal(map[string]string{
			"type": "text",
			"text": envelope,
		})
		if err != nil {
			return msgs
		}
		nextParts := make([]json.RawMessage, 0, len(parts)+1)
		nextParts = append(nextParts, ctxPart)
		nextParts = append(nextParts, parts...)
		enc, err := json.Marshal(nextParts)
		if err != nil {
			return msgs
		}
		obj["content"] = enc
	}

	updatedMsg, err := json.Marshal(obj)
	if err != nil {
		return msgs
	}
	out := slices.Clone(msgs)
	out[lastUser] = updatedMsg
	return out
}

// formatTeamModuleRoster builds a compact, server-authoritative summary of each profile's Nyxholm
// module permissions for group orchestration turns.
func formatTeamModuleRoster(roster []Profile) string {
	if len(roster) == 0 {
		return ""
	}
	var b strings.Builder
	b.WriteString("## Live Nyxholm Team Module Assignments (Authoritative, FULL ACCESS per Assigned Module)\n")
	for _, p := range roster {
		if len(p.Modules) == 0 {
			fmt.Fprintf(&b, "- @%s: no Nyxholm app modules assigned\n", p.Name)
			continue
		}
		labels := make([]string, 0, len(p.Modules))
		for _, id := range p.Modules {
			labels = append(labels, fmt.Sprintf("%s (%s)", id, moduleLabels[id]))
		}
		fmt.Fprintf(&b, "- @%s: %s\n", p.Name, strings.Join(labels, "; "))
	}
	b.WriteString("Always delegate Nyxholm module tasks to the profile that owns that module via `@Name`.")
	return b.String()
}
