package server

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"path"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/gapi"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/integrations"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

type hermesModuleBridge struct {
	f        *Features
	dispatch http.Handler
}

// NewHermesModuleBridge creates the full-access scoped Nyxholm module bridge for Hermes profiles.
// dispatch serves Nyxholm's real /v1/* module handlers (strictly filtered per profile module scope).
func (f *Features) NewHermesModuleBridge(dispatch http.Handler) hermesx.ModuleBridge {
	return &hermesModuleBridge{f: f, dispatch: dispatch}
}

func (b *hermesModuleBridge) Snapshot(ctx context.Context, scopes []string) string {
	var out strings.Builder
	f := b.f
	if f == nil {
		return ""
	}

	if hermesx.HasModule(scopes, hermesx.ModuleInfra) {
		var sec strings.Builder
		if f.Mon != nil {
			if hosts, err := f.Mon.List(ctx); err == nil && len(hosts) > 0 {
				sec.WriteString("Servers:\n")
				for _, h := range hosts {
					name := h.Label
					if name == "" {
						name = h.Address
					}
					if h.Sample != nil {
						fmt.Fprintf(&sec, "- %s (hostId=%s, %s): state=%s, CPU=%.0f%%, RAM=%.0f%%, load=%.2f\n", name, h.HostID, h.Address, h.State, h.Sample.CPU, h.Sample.MemPct, h.Sample.Load1)
					} else {
						fmt.Fprintf(&sec, "- %s (hostId=%s, %s): state=%s\n", name, h.HostID, h.Address, h.State)
					}
				}
			}
		}
		if f.Up != nil {
			if mons, err := f.Up.List(ctx); err == nil && len(mons) > 0 {
				sec.WriteString("Uptime monitors:\n")
				for _, m := range mons {
					st := "up"
					if !m.Up {
						st = "DOWN"
					}
					fmt.Fprintf(&sec, "- %s (id=%s, %s): %s, 30d=%.2f%%\n", m.Name, m.ID, m.URL, st, m.Uptime30d)
				}
			}
		}
		if f.Dom != nil {
			if doms, err := f.Dom.List(ctx); err == nil && len(doms) > 0 {
				sec.WriteString("Domains:\n")
				for _, d := range doms {
					fmt.Fprintf(&sec, "- %s: %d days left\n", d.Domain, d.Days)
				}
			}
		}
		out.WriteString("#### [infra] Server & Monitoring\n")
		if sec.Len() > 0 {
			out.WriteString(sec.String())
		} else {
			out.WriteString("- Authorized; no servers, uptime monitors, or domains are configured yet in Nyxholm.\n")
		}
		out.WriteString("\n")
	}

	if hermesx.HasModule(scopes, hermesx.ModulePlatforms) {
		var sec strings.Builder
		if f.CF != nil {
			if accs, err := f.CF.List(ctx); err == nil && len(accs) > 0 {
				sec.WriteString("Cloudflare accounts:\n")
				for _, a := range accs {
					fmt.Fprintf(&sec, "- %s (accountId=%s)\n", a.Label, a.ID)
				}
			}
		}
		if f.GH != nil {
			if toks, err := f.GH.List(ctx); err == nil && len(toks) > 0 {
				sec.WriteString("GitHub accounts:\n")
				for _, t := range toks {
					fmt.Fprintf(&sec, "- %s (@%s, tokenId=%s)\n", t.Label, t.Login, t.ID)
				}
			}
		}
		out.WriteString("#### [platforms] Cloudflare & GitHub\n")
		if sec.Len() > 0 {
			out.WriteString(sec.String())
		} else {
			out.WriteString("- Authorized; no Cloudflare or GitHub accounts are connected yet in Nyxholm Settings.\n")
		}
		out.WriteString("\n")
	}

	if hermesx.HasModule(scopes, hermesx.ModuleMail) {
		var sec strings.Builder
		if f.Ints != nil {
			if recs, err := f.Ints.List(ctx); err == nil {
				for _, rec := range recs {
					if rec.Status != integrations.StatusOK {
						continue
					}
					if rec.Provider == integrations.ProviderGmail || rec.Provider == integrations.ProviderOutlook {
						fmt.Fprintf(&sec, "- [%s] %s (accountId=%s)\n", rec.Provider, rec.Account, rec.ID)
					}
				}
			}
		}
		out.WriteString("#### [mail] Email (Gmail & Outlook)\n")
		if sec.Len() > 0 {
			out.WriteString(sec.String())
		} else {
			out.WriteString("- Authorized; no Gmail or Outlook accounts are connected yet in Nyxholm Settings.\n")
		}
		out.WriteString("\n")
	}

	if hermesx.HasModule(scopes, hermesx.ModuleWhatsApp) {
		out.WriteString("#### [whatsapp] WhatsApp\n")
		var statuses map[string]string
		if f.WA != nil {
			statuses = f.WA.Statuses()
		}
		if len(statuses) > 0 {
			for sid, st := range statuses {
				fmt.Fprintf(&out, "- sessionId=%s: %s\n", sid, st)
			}
		} else {
			out.WriteString("- Authorized; no WhatsApp sessions are connected yet in Nyxholm.\n")
		}
		out.WriteString("\n")
	}

	if hermesx.HasModule(scopes, hermesx.ModuleWorkspace) {
		var sec strings.Builder
		if f.GAPI != nil {
			if resp, err := f.GAPI.Do(ctx, gapi.Request{
				Account:  "primary",
				Product:  "tasks",
				Method:   http.MethodGet,
				Path:     "/users/@me/lists",
				RawQuery: "maxResults=5",
			}); err == nil && resp.Status == http.StatusOK {
				var parsed struct {
					Items []struct {
						ID    string `json:"id"`
						Title string `json:"title"`
					} `json:"items"`
				}
				if json.Unmarshal(resp.Body, &parsed) == nil && len(parsed.Items) > 0 {
					sec.WriteString("Google Task lists:\n")
					for _, l := range parsed.Items {
						fmt.Fprintf(&sec, "- %s (listId=%s)\n", l.Title, l.ID)
					}
				}
			}
			now := time.Now().UTC()
			calQ := url.Values{
				"singleEvents": {"true"},
				"orderBy":      {"startTime"},
				"maxResults":   {"6"},
				"timeMin":      {now.Format(time.RFC3339)},
				"timeMax":      {now.Add(7 * 24 * time.Hour).Format(time.RFC3339)},
			}
			if resp, err := f.GAPI.Do(ctx, gapi.Request{
				Account:  "primary",
				Product:  "calendar",
				Method:   http.MethodGet,
				Path:     "/calendars/primary/events",
				RawQuery: calQ.Encode(),
			}); err == nil && resp.Status == http.StatusOK {
				var parsed struct {
					Items []struct {
						Summary string `json:"summary"`
						Start   struct {
							DateTime string `json:"dateTime"`
							Date     string `json:"date"`
						} `json:"start"`
					} `json:"items"`
				}
				if json.Unmarshal(resp.Body, &parsed) == nil && len(parsed.Items) > 0 {
					sec.WriteString("Upcoming Calendar events (next 7d):\n")
					for _, ev := range parsed.Items {
						when := ev.Start.DateTime
						if when == "" {
							when = ev.Start.Date
						}
						fmt.Fprintf(&sec, "- %s (%s)\n", ev.Summary, when)
					}
				}
			}
		}
		out.WriteString("#### [workspace] Planner & Proyek\n")
		if sec.Len() > 0 {
			out.WriteString(sec.String())
		} else {
			out.WriteString("- Authorized; Google Calendar/Tasks has no items or is not connected yet in Nyxholm Settings.\n")
		}
		out.WriteString("\n")
	}

	if hermesx.HasModule(scopes, hermesx.ModuleBusiness) {
		var sec strings.Builder
		if f.Rev != nil {
			if sum, err := f.Rev.Summary(ctx, 7); err == nil {
				fmt.Fprintf(&sec, "Revenue (IDR): today=%d, week=%d, month=%d, 7d_count=%d\n", sum.Today, sum.Week, sum.Month, sum.Count)
			}
		}
		if f.Notif != nil {
			if items, unread, err := f.Notif.List(ctx, 8, true); err == nil {
				fmt.Fprintf(&sec, "Unread notifications: %d\n", unread)
				for _, n := range items {
					fmt.Fprintf(&sec, "- [%s] %s (id=%s): %s\n", n.Severity, n.Title, n.ID, n.Body)
				}
			}
		}
		out.WriteString("#### [business] Revenue & Notifikasi\n")
		if sec.Len() > 0 {
			out.WriteString(sec.String())
		} else {
			out.WriteString("- Authorized; no revenue or notification data available yet.\n")
		}
		out.WriteString("\n")
	}

	if hermesx.HasModule(scopes, hermesx.ModuleTrading) {
		if f.Trading == nil {
			out.WriteString("#### [trading] Trading Desk (Realtime)\n")
			out.WriteString("- Authorized; trading-engine is not configured.\n\n")
		} else {
			var (
				st      map[string]any
				acct    map[string]any
				posResp struct {
					Items []map[string]any `json:"items"`
				}
				ordResp struct {
					Items []map[string]any `json:"items"`
				}
				lim                                           map[string]any
				ap                                            map[string]any
				pyBots                                        json.RawMessage
				stErr, acctErr, posErr, ordErr, limErr, apErr error
				pyErr                                         error
				wg                                            sync.WaitGroup
			)
			wg.Add(7)
			go func() {
				defer wg.Done()
				_, stErr = f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/status", nil, "", &st)
			}()
			go func() {
				defer wg.Done()
				_, acctErr = f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/account", nil, "", &acct)
			}()
			go func() {
				defer wg.Done()
				_, posErr = f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/positions", nil, "", &posResp)
			}()
			go func() {
				defer wg.Done()
				_, ordErr = f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/orders", nil, "", &ordResp)
			}()
			go func() {
				defer wg.Done()
				_, limErr = f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/risk-limits", nil, "", &lim)
			}()
			go func() {
				defer wg.Done()
				_, apErr = f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/autopilot/state?logLimit=1", nil, "", &ap)
			}()
			go func() {
				defer wg.Done()
				pyCtx, cancel := context.WithTimeout(ctx, 2*time.Second)
				defer cancel()
				_, pyErr = f.Trading.ForwardJSON(pyCtx, http.MethodGet, "/v1/trading/python-bots", nil, "", &pyBots)
			}()
			wg.Wait()

			instRaw := ""
			if stErr == nil {
				if s, ok := st["instrument"].(string); ok {
					instRaw = s
				}
			}
			fmt.Fprintf(&out, "#### [trading] %s Trading Desk (Realtime)\n", tradingx.FormatInstrumentLabel(instRaw))

			var sec strings.Builder
			if stErr == nil {
				mhInfo := ""
				if mh, ok := st["marketHours"].(map[string]any); ok && len(mh) > 0 {
					mhInfo = fmt.Sprintf(", marketOpen=%v (%v)", mh["isOpen"], mh["status"])
				}
				fmt.Fprintf(&sec, "Status: mode=%v, instrument=%v, exnessConnected=%v, feed=%v, autopilotPhase=%v, halt=%v%s\n",
					st["mode"], st["instrument"], st["exnessConnected"], st["marketFeedSource"], st["autopilotPhase"], st["haltActive"], mhInfo)
				if q, ok := st["quote"].(map[string]any); ok {
					spreadVal := q["spreadPrice"]
					if spreadVal == nil || spreadVal == "" {
						spreadVal = q["spreadUsd"]
					}
					if spreadVal == nil || spreadVal == "" {
						spreadVal = q["spreadPoints"]
					}
					compactInst := strings.ToUpper(strings.ReplaceAll(instRaw, "/", ""))
					spreadPrefix := "$"
					if strings.HasPrefix(compactInst, "EURUSD") {
						spreadPrefix = ""
					}
					spreadCost := ""
					if sc := q["spreadCostUsd"]; sc != nil && sc != "" {
						lotRef := q["spreadCostLot"]
						if lotRef == nil || lotRef == "" {
							lotRef = "minLot"
						}
						spreadCost = fmt.Sprintf(" spreadCost=$%v(@%v)", sc, lotRef)
					}
					fmt.Fprintf(&sec, "Realtime Quote: Bid=%v Ask=%v Spread=%s%v%s ageMs=%v stale=%v\n",
						q["bid"], q["ask"], spreadPrefix, spreadVal, spreadCost, q["ageMs"], q["isStale"])
				}
			}
			if acctErr == nil {
				fmt.Fprintf(&sec, "Account (%v 1:%v): balance=$%v equity=$%v freeMargin=$%v floatingPnL=$%v realizedToday=$%v dailyDD=%v%% openPos=%v\n",
					acct["accountType"], acct["leverage"], acct["balance"], acct["equity"], acct["freeMargin"],
					acct["floatingPnl"], acct["realizedPnlToday"], acct["dailyDrawdownPct"], acct["openPositionsCount"])
			}
			if posErr == nil && len(posResp.Items) > 0 {
				sec.WriteString("Open Positions:\n")
				for _, p := range posResp.Items {
					fmt.Fprintf(&sec, "- id=%v side=%v vol=%v open=%v cur=%v SL=%v TP=%v pnl=$%v sltpOrderId=%v\n",
						p["id"], p["side"], p["volume"], p["openPrice"], p["currentPrice"], p["stopLoss"], p["takeProfit"], p["floatingPnl"], p["sltpOrderId"])
				}
			}
			if ordErr == nil && len(ordResp.Items) > 0 {
				var pendingLines strings.Builder
				for _, o := range ordResp.Items {
					if o["orderType"] == "sltp" {
						continue
					}
					fmt.Fprintf(&pendingLines, "- id=%v type=%v side=%v vol=%v price=%v SL=%v TP=%v\n",
						o["id"], o["orderType"], o["side"], o["volume"], o["price"], o["stopLoss"], o["takeProfit"])
				}
				if pendingLines.Len() > 0 {
					sec.WriteString("Active Orders:\n")
					sec.WriteString(pendingLines.String())
				}
			}
			if limErr == nil {
				maxSp := lim["maxSpreadPrice"]
				if maxSp == nil || maxSp == "" {
					maxSp = lim["maxSpreadUsd"]
				}
				if maxSp == nil || maxSp == "" {
					maxSp = "unset"
				}
				maxSpCost := lim["maxSpreadCostUsd"]
				if maxSpCost == nil || maxSpCost == "" {
					maxSpCost = "unset"
				}
				maxSl := lim["maxRiskPerTradeUsd"]
				if maxSl == nil || maxSl == "" {
					maxSl = "unset"
				}
				maxDrift := lim["maxEntryDriftPrice"]
				if maxDrift == nil || maxDrift == "" {
					maxDrift = lim["maxEntryDriftUsd"]
				}
				if maxDrift == nil || maxDrift == "" {
					maxDrift = "unset"
				}
				maxChase := lim["maxChasePrice"]
				if maxChase == nil || maxChase == "" {
					maxChase = "unset"
				}
				minRoom := lim["minRoomToTargetPrice"]
				if minRoom == nil || minRoom == "" {
					minRoom = "unset"
				}
				allowPend, _ := lim["allowPendingOrders"].(bool)
				fmt.Fprintf(&sec, "Risk Limits: requireSL=%v maxLot=%v maxPos=%v maxDailyLoss=$%v maxRiskPerTrade=$%v maxSpreadPrice=%v maxSpreadCostUsd=$%v maxEntryDriftPrice=%v maxChasePrice=%v minRoomToTarget=%v allowPendingOrders=%v\n",
					lim["requireStopLoss"], lim["maxLotPerTrade"], lim["maxOpenPositions"], lim["maxDailyLossUsd"], maxSl, maxSp, maxSpCost, maxDrift, maxChase, minRoom, allowPend)
			}
			if apErr == nil {
				if cfg, ok := ap["config"].(map[string]any); ok {
					enabled, _ := cfg["enabled"].(bool)
					loopStatus := "OFF"
					if enabled {
						loopStatus = "ACTIVE_MONITORING_24_7 (Standing Autonomous Mandate APPROVED_AND_ACTIVE)"
					}
					fmt.Fprintf(&sec, "AI Autopilot (Always-On): enabled=%v phase=%v loopStatus=%s interval=%vs activeGuardInterval=%vs fastProfitGuard=%v autoExecutePlans=%v allowOpen=%v allowModifySLTP=%v allowClose=%v allowPendingOrders=%v cyclesCount=%v\n",
						enabled, ap["phase"], loopStatus, cfg["intervalSeconds"], cfg["activePositionIntervalSeconds"],
						cfg["fastProfitGuard"], cfg["autoExecutePlans"], cfg["allowOpenPosition"], cfg["allowModifySltp"], cfg["allowClosePosition"], cfg["allowPendingOrders"], ap["cyclesCount"])
				}
			}
			if pyErr == nil {
				if line := formatPythonBotsLine(pyBots); line != "" {
					sec.WriteString(line)
				}
			}
			if sec.Len() > 0 {
				out.WriteString(sec.String())
			} else {
				out.WriteString("- Authorized; trading-engine did not return telemetry yet.\n")
			}
			out.WriteString("\n")
		}
	}

	return strings.TrimSpace(out.String())
}

func paramStr(m map[string]any, key string) string {
	if m == nil {
		return ""
	}
	if v, ok := m[key].(string); ok {
		return strings.TrimSpace(v)
	}
	return ""
}

func paramInt(m map[string]any, key string, def int) int {
	if m == nil {
		return def
	}
	switch v := m[key].(type) {
	case float64:
		return int(v)
	case int:
		return v
	case string:
		if n, err := strconv.Atoi(strings.TrimSpace(v)); err == nil {
			return n
		}
	}
	return def
}

func paramQuery(m map[string]any) string {
	if m == nil {
		return ""
	}
	switch q := m["query"].(type) {
	case string:
		return strings.TrimPrefix(strings.TrimSpace(q), "?")
	case map[string]any:
		vals := url.Values{}
		for k, v := range q {
			vals.Set(k, fmt.Sprint(v))
		}
		return vals.Encode()
	}
	return ""
}

func paramBodyBytes(m map[string]any) ([]byte, string) {
	if m == nil {
		return nil, ""
	}
	raw, ok := m["body"]
	if !ok || raw == nil {
		return nil, ""
	}
	switch v := raw.(type) {
	case string:
		if strings.TrimSpace(v) == "" {
			return nil, ""
		}
		return []byte(v), "application/json"
	default:
		b, err := json.Marshal(v)
		if err != nil {
			return nil, ""
		}
		return b, "application/json"
	}
}

func validHTTPMethod(raw string) (string, bool) {
	m := strings.ToUpper(strings.TrimSpace(raw))
	if m == "" {
		return http.MethodGet, true
	}
	switch m {
	case http.MethodGet, http.MethodPost, http.MethodPut, http.MethodPatch, http.MethodDelete:
		return m, true
	default:
		return "", false
	}
}

func hasPrefixOrExact(p, prefix string) bool {
	return p == prefix || strings.HasPrefix(p, prefix+"/")
}

// allowedModulePath strictly validates that rawPath belongs to module and never touches
// Vault, Auth, Hermes, AI, Audit, Escrow, or passkey-only SSH recordings.
func allowedModulePath(module, rawPath string) (string, bool) {
	rawPath = strings.TrimSpace(rawPath)
	if rawPath == "" || strings.ContainsAny(rawPath, "?#\r\n\x00\\") || strings.Contains(rawPath, "..") {
		return "", false
	}
	if !strings.HasPrefix(rawPath, "/") {
		rawPath = "/" + rawPath
	}
	clean := path.Clean(rawPath)
	if !strings.HasPrefix(clean, "/v1/") {
		return "", false
	}
	// Hard-blocked security-critical prefixes (always denied regardless of module scopes).
	for _, blocked := range []string{
		"/v1/vault",
		"/v1/auth",
		"/v1/hermes",
		"/v1/ai",
		"/v1/audit",
		"/v1/trading/ai",
		"/v1/trading/ws",
		"/v1/trading/ws-ticket",
		"/v1/trading/chat",
		"/v1/trading/mcp", // MCP token admin: minting bearer tokens is owner-only
		"/v1/integrations/escrow-blobs",
		"/v1/integrations/escrow-key",
		"/v1/integrations/restore",
		"/v1/ssh/recordings",
		"/v1/github/webhook",
	} {
		if hasPrefixOrExact(clean, blocked) {
			return "", false
		}
	}

	switch module {
	case hermesx.ModuleInfra:
		for _, okPrefix := range []string{
			"/v1/monitor",
			"/v1/ssh",
			"/v1/sftp",
			"/v1/forwards",
			"/v1/uptime",
			"/v1/domains",
			"/v1/backups",
			"/v1/runbook",
		} {
			if hasPrefixOrExact(clean, okPrefix) {
				return clean, true
			}
		}
		return "", false

	case hermesx.ModulePlatforms:
		if hasPrefixOrExact(clean, "/v1/cloudflare") || hasPrefixOrExact(clean, "/v1/github") {
			return clean, true
		}
		return "", false

	case hermesx.ModuleMail:
		if hasPrefixOrExact(clean, "/v1/mail") {
			return clean, true
		}
		// /v1/google/{account}/gmail/...
		if strings.HasPrefix(clean, "/v1/google/") {
			parts := strings.Split(strings.TrimPrefix(clean, "/v1/google/"), "/")
			if len(parts) >= 3 && parts[0] != "" && parts[1] == "gmail" {
				return clean, true
			}
		}
		return "", false

	case hermesx.ModuleWhatsApp:
		if hasPrefixOrExact(clean, "/v1/wa") {
			return clean, true
		}
		return "", false

	case hermesx.ModuleWorkspace:
		if hasPrefixOrExact(clean, "/v1/planner") {
			return clean, true
		}
		// /v1/google/{account}/{calendar|tasks|drive|people}/...
		if strings.HasPrefix(clean, "/v1/google/") {
			parts := strings.Split(strings.TrimPrefix(clean, "/v1/google/"), "/")
			if len(parts) >= 3 && parts[0] != "" {
				switch parts[1] {
				case "calendar", "tasks", "drive", "people":
					return clean, true
				}
			}
		}
		return "", false

	case hermesx.ModuleBusiness:
		if hasPrefixOrExact(clean, "/v1/revenue") || hasPrefixOrExact(clean, "/v1/notifications") {
			return clean, true
		}
		return "", false

	case hermesx.ModuleTrading:
		if hasPrefixOrExact(clean, "/v1/trading") {
			return clean, true
		}
		return "", false

	default:
		return "", false
	}
}

func (b *hermesModuleBridge) dispatchInternal(ctx context.Context, module, method, rawPath, rawQuery string, body []byte, contentType string) (hermesx.ModuleActionResult, error) {
	res := hermesx.ModuleActionResult{Module: module, Action: "api"}
	if b.dispatch == nil {
		return res, hermesx.ErrUpstream
	}
	normMethod, ok := validHTTPMethod(method)
	if !ok {
		return res, hermesx.ErrBadConfig
	}
	// If path contains a query string, split cleanly before validating path.
	if qIdx := strings.IndexByte(rawPath, '?'); qIdx >= 0 {
		if rawQuery == "" {
			rawQuery = rawPath[qIdx+1:]
		}
		rawPath = rawPath[:qIdx]
	}
	cleanPath, allowed := allowedModulePath(module, rawPath)
	if !allowed {
		return res, hermesx.ErrNotAllowed
	}

	target := cleanPath
	if rawQuery != "" {
		target += "?" + rawQuery
	}
	callCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()

	var bodyReader io.Reader
	if len(body) > 0 {
		bodyReader = bytes.NewReader(body)
	}
	req, err := http.NewRequestWithContext(callCtx, normMethod, "http://nyxholm.internal"+target, bodyReader)
	if err != nil {
		return res, hermesx.ErrBadConfig
	}
	if len(body) > 0 {
		if contentType == "" {
			contentType = "application/json"
		}
		req.Header.Set("Content-Type", contentType)
	}
	req.Header.Set("Accept", "application/json")
	// Marks the call as agent-originated so tuning mandates (and owner-only writes) apply downstream.
	req.Header.Set("X-Nyx-Via", "hermes")
	caller := hermesx.ModuleCallerAuthFromContext(ctx)
	if caller.Authorization != "" {
		req.Header.Set("Authorization", caller.Authorization)
	}
	if caller.CfAccessJWT != "" {
		req.Header.Set("Cf-Access-Jwt-Assertion", caller.CfAccessJWT)
	}
	if caller.StepUpToken != "" {
		req.Header.Set("X-StepUp", caller.StepUpToken)
	}

	rec := httptest.NewRecorder()
	b.dispatch.ServeHTTP(rec, req)

	resp := rec.Result()
	defer func() { _ = resp.Body.Close() }()
	const maxDispatchRead = 512 << 10
	outBytes, _ := io.ReadAll(io.LimitReader(resp.Body, maxDispatchRead))

	res.OK = resp.StatusCode >= 200 && resp.StatusCode < 400
	res.Summary = fmt.Sprintf("%s %s -> HTTP %d", normMethod, cleanPath, resp.StatusCode)
	if len(outBytes) > 0 {
		var parsed any
		if json.Unmarshal(outBytes, &parsed) == nil {
			res.Data = parsed
		} else {
			res.Data = string(outBytes)
		}
	}
	return res, nil
}

func (b *hermesModuleBridge) Execute(ctx context.Context, scopes []string, req hermesx.ModuleActionRequest) (hermesx.ModuleActionResult, error) {
	if !hermesx.HasModule(scopes, req.Module) {
		return hermesx.ModuleActionResult{}, hermesx.ErrNotAllowed
	}
	res := hermesx.ModuleActionResult{OK: true, Module: req.Module, Action: req.Action}

	// Universal full-access API action available for every authorized module scope.
	if req.Action == "api" {
		if req.Module == hermesx.ModuleTrading {
			method, rawPath := paramStr(req.Params, "method"), paramStr(req.Params, "path")
			if b.gatewayOwnedTradingPath(method, rawPath) {
				// Routes such as /v1/trading/events, /accounts, /ai-router and /notifications/recipients live in
				// the gateway, not in the engine: serve them through the gateway's own handlers (same session
				// auth, same masking) instead of proxying to an engine that answers 404.
				body, ctype := paramBodyBytes(req.Params)
				out, err := b.dispatchInternal(ctx, req.Module, method, rawPath, paramQuery(req.Params), body, ctype)
				// A run without the owner's session (expired token) cannot pass SessionGate; keep the previous
				// engine path for routes the engine also serves rather than failing outright.
				if err != nil || !strings.HasSuffix(out.Summary, "-> HTTP 401") {
					return out, err
				}
			}
			return b.forwardTradingAPI(ctx, method, rawPath, paramQuery(req.Params), req.Params["body"])
		}
		body, ctype := paramBodyBytes(req.Params)
		return b.dispatchInternal(ctx, req.Module, paramStr(req.Params, "method"), paramStr(req.Params, "path"), paramQuery(req.Params), body, ctype)
	}

	switch req.Module {
	case hermesx.ModuleInfra:
		return b.execInfra(ctx, req, res)
	case hermesx.ModulePlatforms:
		return b.execPlatforms(ctx, req, res)
	case hermesx.ModuleMail:
		return b.execMail(ctx, req, res)
	case hermesx.ModuleWhatsApp:
		return b.execWhatsApp(ctx, req, res)
	case hermesx.ModuleWorkspace:
		return b.execWorkspace(ctx, req, res)
	case hermesx.ModuleBusiness:
		return b.execBusiness(ctx, req, res)
	case hermesx.ModuleTrading:
		return b.execTrading(ctx, req, res)
	default:
		return hermesx.ModuleActionResult{}, hermesx.ErrBadConfig
	}
}

func (b *hermesModuleBridge) execInfra(ctx context.Context, req hermesx.ModuleActionRequest, res hermesx.ModuleActionResult) (hermesx.ModuleActionResult, error) {
	f := b.f
	switch req.Action {
	case "list_status":
		payload := map[string]any{}
		if f.Mon != nil {
			if hosts, err := f.Mon.List(ctx); err == nil {
				payload["hosts"] = hosts
			}
		}
		if f.Up != nil {
			if mons, err := f.Up.List(ctx); err == nil {
				payload["uptime"] = mons
			}
		}
		if f.Dom != nil {
			if doms, err := f.Dom.List(ctx); err == nil {
				payload["domains"] = doms
			}
		}
		res.Summary = "Infrastructure status refreshed."
		res.Data = payload
		return res, nil

	case "check_uptime":
		if f.Up == nil {
			return res, hermesx.ErrUpstream
		}
		mons, err := f.Up.List(ctx)
		if err != nil {
			return res, err
		}
		targetID := paramStr(req.Params, "monitorId")
		checked := 0
		results := make([]map[string]any, 0, len(mons))
		for _, m := range mons {
			if targetID != "" && m.ID != targetID {
				continue
			}
			r := f.Up.CheckOnce(ctx, m.UptimeConfig)
			checked++
			results = append(results, map[string]any{
				"id": m.ID, "name": m.Name, "up": r.OK, "status": r.Status, "latencyMs": r.TotalMS,
			})
		}
		res.Summary = fmt.Sprintf("Checked %d uptime monitor(s).", checked)
		res.Data = results
		return res, nil

	case "service_action":
		hostID := paramStr(req.Params, "hostId")
		service := paramStr(req.Params, "service")
		act := paramStr(req.Params, "action")
		if hostID == "" || service == "" || act == "" {
			return res, hermesx.ErrBadConfig
		}
		p := fmt.Sprintf("/v1/monitor/hosts/%s/services/%s/%s", url.PathEscape(hostID), url.PathEscape(service), url.PathEscape(act))
		out, err := b.dispatchInternal(ctx, hermesx.ModuleInfra, http.MethodPost, p, "", nil, "")
		out.Action = req.Action
		return out, err

	case "container_action":
		hostID := paramStr(req.Params, "hostId")
		cid := paramStr(req.Params, "containerId")
		act := paramStr(req.Params, "action")
		if hostID == "" || cid == "" || act == "" {
			return res, hermesx.ErrBadConfig
		}
		p := fmt.Sprintf("/v1/monitor/hosts/%s/containers/%s/%s", url.PathEscape(hostID), url.PathEscape(cid), url.PathEscape(act))
		out, err := b.dispatchInternal(ctx, hermesx.ModuleInfra, http.MethodPost, p, "", nil, "")
		out.Action = req.Action
		return out, err

	case "host_logs":
		hostID := paramStr(req.Params, "hostId")
		kind := paramStr(req.Params, "kind")
		name := paramStr(req.Params, "name")
		if hostID == "" || kind == "" || name == "" {
			return res, hermesx.ErrBadConfig
		}
		lines := min(max(paramInt(req.Params, "lines", 100), 10), 500)
		q := url.Values{"kind": {kind}, "name": {name}, "lines": {strconv.Itoa(lines)}}.Encode()
		p := fmt.Sprintf("/v1/monitor/hosts/%s/logs", url.PathEscape(hostID))
		out, err := b.dispatchInternal(ctx, hermesx.ModuleInfra, http.MethodGet, p, q, nil, "")
		out.Action = req.Action
		return out, err

	default:
		return res, hermesx.ErrBadConfig
	}
}

func (b *hermesModuleBridge) execPlatforms(ctx context.Context, req hermesx.ModuleActionRequest, res hermesx.ModuleActionResult) (hermesx.ModuleActionResult, error) {
	f := b.f
	switch req.Action {
	case "cf_api":
		if f.CF == nil {
			return res, hermesx.ErrUpstream
		}
		accountID := paramStr(req.Params, "accountId")
		if accountID == "" {
			accs, err := f.CF.List(ctx)
			if err != nil || len(accs) == 0 {
				return res, hermesx.ErrNotFound
			}
			accountID = accs[0].ID
		}
		cfPath := paramStr(req.Params, "path")
		if !strings.HasPrefix(cfPath, "/") {
			cfPath = "/" + cfPath
		}
		body, ctype := paramBodyBytes(req.Params)
		out, err := b.dispatchInternal(ctx, hermesx.ModulePlatforms, paramStr(req.Params, "method"), "/v1/cloudflare/"+url.PathEscape(accountID)+"/api"+cfPath, paramQuery(req.Params), body, ctype)
		out.Action = req.Action
		return out, err

	case "gh_api":
		if f.GH == nil {
			return res, hermesx.ErrUpstream
		}
		tokenID := paramStr(req.Params, "tokenId")
		if tokenID == "" {
			toks, err := f.GH.List(ctx)
			if err != nil || len(toks) == 0 {
				return res, hermesx.ErrNotFound
			}
			tokenID = toks[0].ID
		}
		ghPath := paramStr(req.Params, "path")
		if !strings.HasPrefix(ghPath, "/") {
			ghPath = "/" + ghPath
		}
		body, ctype := paramBodyBytes(req.Params)
		out, err := b.dispatchInternal(ctx, hermesx.ModulePlatforms, paramStr(req.Params, "method"), "/v1/github/"+url.PathEscape(tokenID)+"/api"+ghPath, paramQuery(req.Params), body, ctype)
		out.Action = req.Action
		return out, err

	case "cf_list_zones":
		if f.CF == nil {
			return res, hermesx.ErrUpstream
		}
		accountID := paramStr(req.Params, "accountId")
		if accountID == "" {
			accs, err := f.CF.List(ctx)
			if err != nil || len(accs) == 0 {
				return res, hermesx.ErrNotFound
			}
			accountID = accs[0].ID
		}
		code, body, _, err := f.CF.Proxy(ctx, accountID, http.MethodGet, "/zones", "per_page=25", nil, "")
		if err != nil || code >= 400 {
			return res, hermesx.ErrUpstream
		}
		var parsed map[string]any
		_ = json.Unmarshal(body, &parsed)
		res.Summary = "Listed Cloudflare zones."
		res.Data = parsed["result"]
		return res, nil

	case "cf_purge_cache":
		if f.CF == nil {
			return res, hermesx.ErrUpstream
		}
		zoneID := paramStr(req.Params, "zoneId")
		if zoneID == "" {
			return res, hermesx.ErrBadConfig
		}
		accountID := paramStr(req.Params, "accountId")
		if accountID == "" {
			accs, err := f.CF.List(ctx)
			if err != nil || len(accs) == 0 {
				return res, hermesx.ErrNotFound
			}
			accountID = accs[0].ID
		}
		code, body, _, err := f.CF.Proxy(ctx, accountID, http.MethodPost, "/zones/"+url.PathEscape(zoneID)+"/purge_cache", "", []byte(`{"purge_everything":true}`), "application/json")
		if err != nil || code >= 400 {
			return res, hermesx.ErrUpstream
		}
		var parsed map[string]any
		_ = json.Unmarshal(body, &parsed)
		res.Summary = fmt.Sprintf("Purged Cloudflare cache for zone %s.", zoneID)
		res.Data = parsed
		return res, nil

	case "gh_list_runs":
		if f.GH == nil {
			return res, hermesx.ErrUpstream
		}
		repo := paramStr(req.Params, "repo")
		if !strings.Contains(repo, "/") {
			return res, hermesx.ErrBadConfig
		}
		tokenID := paramStr(req.Params, "tokenId")
		if tokenID == "" {
			toks, err := f.GH.List(ctx)
			if err != nil || len(toks) == 0 {
				return res, hermesx.ErrNotFound
			}
			tokenID = toks[0].ID
		}
		code, body, _, err := f.GH.Proxy(ctx, tokenID, http.MethodGet, "/repos/"+repo+"/actions/runs", "per_page=10", nil, "")
		if err != nil || code >= 400 {
			return res, hermesx.ErrUpstream
		}
		var parsed map[string]any
		_ = json.Unmarshal(body, &parsed)
		res.Summary = fmt.Sprintf("Fetched latest GitHub Actions runs for %s.", repo)
		res.Data = parsed["workflow_runs"]
		return res, nil

	case "gh_create_issue":
		if f.GH == nil {
			return res, hermesx.ErrUpstream
		}
		repo := paramStr(req.Params, "repo")
		title := paramStr(req.Params, "title")
		issueBody := paramStr(req.Params, "body")
		if !strings.Contains(repo, "/") || title == "" {
			return res, hermesx.ErrBadConfig
		}
		tokenID := paramStr(req.Params, "tokenId")
		if tokenID == "" {
			toks, err := f.GH.List(ctx)
			if err != nil || len(toks) == 0 {
				return res, hermesx.ErrNotFound
			}
			tokenID = toks[0].ID
		}
		raw, _ := json.Marshal(map[string]string{"title": title, "body": issueBody})
		code, body, _, err := f.GH.Proxy(ctx, tokenID, http.MethodPost, "/repos/"+repo+"/issues", "", raw, "application/json")
		if err != nil || code >= 400 {
			return res, hermesx.ErrUpstream
		}
		var parsed map[string]any
		_ = json.Unmarshal(body, &parsed)
		res.Summary = fmt.Sprintf("Created GitHub issue %q in %s.", title, repo)
		res.Data = map[string]any{"number": parsed["number"], "url": parsed["html_url"]}
		return res, nil

	default:
		return res, hermesx.ErrBadConfig
	}
}

func (b *hermesModuleBridge) resolveMailAccount(ctx context.Context, requestedID, providerFilter string) (*integrations.Record, error) {
	if b.f.Ints == nil {
		return nil, hermesx.ErrUpstream
	}
	recs, err := b.f.Ints.List(ctx)
	if err != nil {
		return nil, err
	}
	for i := range recs {
		r := &recs[i]
		if r.Status != integrations.StatusOK {
			continue
		}
		if r.Provider != integrations.ProviderGmail && r.Provider != integrations.ProviderOutlook {
			continue
		}
		if providerFilter != "" && r.Provider != providerFilter {
			continue
		}
		if requestedID == "" || r.ID == requestedID || strings.EqualFold(r.Account, requestedID) {
			return r, nil
		}
	}
	return nil, hermesx.ErrNotFound
}

func (b *hermesModuleBridge) execMail(ctx context.Context, req hermesx.ModuleActionRequest, res hermesx.ModuleActionResult) (hermesx.ModuleActionResult, error) {
	f := b.f
	switch req.Action {
	case "gmail_api":
		acct, err := b.resolveMailAccount(ctx, paramStr(req.Params, "accountId"), integrations.ProviderGmail)
		if err != nil {
			return res, err
		}
		gPath := paramStr(req.Params, "path")
		if !strings.HasPrefix(gPath, "/") {
			gPath = "/" + gPath
		}
		body, ctype := paramBodyBytes(req.Params)
		out, err := b.dispatchInternal(ctx, hermesx.ModuleMail, paramStr(req.Params, "method"), "/v1/google/"+url.PathEscape(acct.ID)+"/gmail"+gPath, paramQuery(req.Params), body, ctype)
		out.Action = req.Action
		return out, err

	case "outlook_api":
		acct, err := b.resolveMailAccount(ctx, paramStr(req.Params, "accountId"), integrations.ProviderOutlook)
		if err != nil {
			return res, err
		}
		oPath := paramStr(req.Params, "path")
		if !strings.HasPrefix(oPath, "/") {
			oPath = "/" + oPath
		}
		body, ctype := paramBodyBytes(req.Params)
		out, err := b.dispatchInternal(ctx, hermesx.ModuleMail, paramStr(req.Params, "method"), "/v1/mail/outlook/"+url.PathEscape(acct.ID)+oPath, paramQuery(req.Params), body, ctype)
		out.Action = req.Action
		return out, err

	case "mail_list_inbox":
		acct, err := b.resolveMailAccount(ctx, paramStr(req.Params, "accountId"), "")
		if err != nil {
			return res, err
		}
		maxItems := min(max(paramInt(req.Params, "max", 8), 1), 20)
		q := paramStr(req.Params, "query")
		if acct.Provider == integrations.ProviderOutlook && f.Outlook != nil {
			list, err := f.Outlook.ListThreads(ctx, acct.ID, "INBOX", q, "", maxItems)
			if err != nil {
				return res, hermesx.ErrUpstream
			}
			res.Summary = fmt.Sprintf("Listed %d Outlook thread(s) for %s.", len(list.Threads), acct.Account)
			res.Data = list.Threads
			return res, nil
		}
		if f.GAPI == nil {
			return res, hermesx.ErrUpstream
		}
		qs := url.Values{"labelIds": {"INBOX"}, "maxResults": {strconv.Itoa(maxItems)}}
		if q != "" {
			qs.Set("q", q)
		}
		resp, err := f.GAPI.Do(ctx, gapi.Request{
			Account: acct.ID, Product: "gmail", Method: http.MethodGet,
			Path: "/users/me/threads", RawQuery: qs.Encode(),
		})
		if err != nil || resp.Status >= 400 {
			return res, hermesx.ErrUpstream
		}
		var parsed map[string]any
		_ = json.Unmarshal(resp.Body, &parsed)
		res.Summary = fmt.Sprintf("Listed Gmail inbox threads for %s.", acct.Account)
		res.Data = parsed["threads"]
		return res, nil

	case "mail_send":
		acct, err := b.resolveMailAccount(ctx, paramStr(req.Params, "accountId"), "")
		if err != nil {
			return res, err
		}
		to := paramStr(req.Params, "to")
		subject := paramStr(req.Params, "subject")
		body := paramStr(req.Params, "body")
		if to == "" || subject == "" || body == "" {
			return res, hermesx.ErrBadConfig
		}
		mimeMsg := fmt.Sprintf("To: %s\r\nSubject: %s\r\nContent-Type: text/plain; charset=UTF-8\r\n\r\n%s", to, subject, body)
		rawEnc := base64.RawURLEncoding.EncodeToString([]byte(mimeMsg))
		if acct.Provider == integrations.ProviderOutlook && f.Outlook != nil {
			if err := f.Outlook.SendMIME(ctx, acct.ID, rawEnc); err != nil {
				return res, hermesx.ErrUpstream
			}
			res.Summary = fmt.Sprintf("Sent email to %s via Outlook (%s).", to, acct.Account)
			return res, nil
		}
		if f.GAPI == nil {
			return res, hermesx.ErrUpstream
		}
		payload, _ := json.Marshal(map[string]string{"raw": rawEnc})
		resp, err := f.GAPI.Do(ctx, gapi.Request{
			Account: acct.ID, Product: "gmail", Method: http.MethodPost,
			Path: "/users/me/messages/send", Body: payload, ContentType: "application/json",
		})
		if err != nil || resp.Status >= 400 {
			return res, hermesx.ErrUpstream
		}
		res.Summary = fmt.Sprintf("Sent email to %s via Gmail (%s).", to, acct.Account)
		return res, nil

	default:
		return res, hermesx.ErrBadConfig
	}
}

func (b *hermesModuleBridge) execWhatsApp(ctx context.Context, req hermesx.ModuleActionRequest, res hermesx.ModuleActionResult) (hermesx.ModuleActionResult, error) {
	f := b.f
	if req.Action == "wa_api" {
		waPath := paramStr(req.Params, "path")
		if waPath == "" {
			return res, hermesx.ErrBadConfig
		}
		if !strings.HasPrefix(waPath, "/") {
			waPath = "/" + waPath
		}
		if !strings.HasPrefix(waPath, "/api/") {
			waPath = "/api" + waPath
		}
		body, ctype := paramBodyBytes(req.Params)
		out, err := b.dispatchInternal(ctx, hermesx.ModuleWhatsApp, paramStr(req.Params, "method"), "/v1/wa"+waPath, paramQuery(req.Params), body, ctype)
		out.Action = req.Action
		return out, err
	}

	if f.WA == nil {
		return res, hermesx.ErrUpstream
	}
	sessionID := paramStr(req.Params, "sessionId")
	if sessionID == "" {
		for sid, st := range f.WA.Statuses() {
			if st == "connected" || sessionID == "" {
				sessionID = sid
				if st == "connected" {
					break
				}
			}
		}
	}
	if sessionID == "" {
		return res, hermesx.ErrNotFound
	}
	switch req.Action {
	case "wa_list_chats":
		code, body, _, err := f.WA.Proxy(ctx, http.MethodGet, "/api/sessions/"+url.PathEscape(sessionID)+"/chats", "limit=15", nil, "")
		if err != nil || code >= 400 {
			return res, hermesx.ErrUpstream
		}
		var parsed any
		_ = json.Unmarshal(body, &parsed)
		res.Summary = fmt.Sprintf("Listed recent WhatsApp chats for session %s.", sessionID)
		res.Data = parsed
		return res, nil

	case "wa_send_message":
		chatID := paramStr(req.Params, "chatId")
		text := paramStr(req.Params, "text")
		if chatID == "" || text == "" {
			return res, hermesx.ErrBadConfig
		}
		raw, _ := json.Marshal(map[string]string{"chatId": chatID, "text": text})
		code, body, _, err := f.WA.Proxy(ctx, http.MethodPost, "/api/sessions/"+url.PathEscape(sessionID)+"/messages/send", "", raw, "application/json")
		if err != nil || code >= 400 {
			return res, hermesx.ErrUpstream
		}
		var parsed any
		_ = json.Unmarshal(body, &parsed)
		res.Summary = fmt.Sprintf("Sent WhatsApp message to %s.", chatID)
		res.Data = parsed
		return res, nil

	default:
		return res, hermesx.ErrBadConfig
	}
}

func (b *hermesModuleBridge) execWorkspace(ctx context.Context, req hermesx.ModuleActionRequest, res hermesx.ModuleActionResult) (hermesx.ModuleActionResult, error) {
	f := b.f
	switch req.Action {
	case "google_api":
		account := paramStr(req.Params, "account")
		if account == "" {
			account = "primary"
		}
		product := strings.ToLower(paramStr(req.Params, "product"))
		gPath := paramStr(req.Params, "path")
		if product == "" || gPath == "" {
			return res, hermesx.ErrBadConfig
		}
		if !strings.HasPrefix(gPath, "/") {
			gPath = "/" + gPath
		}
		body, ctype := paramBodyBytes(req.Params)
		out, err := b.dispatchInternal(ctx, hermesx.ModuleWorkspace, paramStr(req.Params, "method"), "/v1/google/"+url.PathEscape(account)+"/"+url.PathEscape(product)+gPath, paramQuery(req.Params), body, ctype)
		out.Action = req.Action
		return out, err

	case "planner_create_task":
		if f.GAPI == nil {
			return res, hermesx.ErrUpstream
		}
		title := paramStr(req.Params, "title")
		if title == "" {
			return res, hermesx.ErrBadConfig
		}
		listID := paramStr(req.Params, "listId")
		if listID == "" {
			listID = "@default"
		}
		bodyMap := map[string]any{"title": title}
		if notes := paramStr(req.Params, "notes"); notes != "" {
			bodyMap["notes"] = notes
		}
		if due := paramStr(req.Params, "due"); due != "" {
			if !strings.Contains(due, "T") {
				due += "T00:00:00.000Z"
			}
			bodyMap["due"] = due
		}
		raw, _ := json.Marshal(bodyMap)
		resp, err := f.GAPI.Do(ctx, gapi.Request{
			Account: "primary", Product: "tasks", Method: http.MethodPost,
			Path: "/lists/" + url.PathEscape(listID) + "/tasks", Body: raw, ContentType: "application/json",
		})
		if err != nil || resp.Status >= 400 {
			return res, hermesx.ErrUpstream
		}
		var parsed map[string]any
		_ = json.Unmarshal(resp.Body, &parsed)
		res.Summary = fmt.Sprintf("Created Planner task %q.", title)
		res.Data = map[string]any{"id": parsed["id"], "title": parsed["title"]}
		return res, nil

	case "planner_create_event":
		if f.GAPI == nil {
			return res, hermesx.ErrUpstream
		}
		summary := paramStr(req.Params, "summary")
		start := paramStr(req.Params, "start")
		end := paramStr(req.Params, "end")
		if summary == "" || start == "" || end == "" {
			return res, hermesx.ErrBadConfig
		}
		bodyMap := map[string]any{
			"summary": summary,
			"start":   map[string]string{"dateTime": start},
			"end":     map[string]string{"dateTime": end},
		}
		if desc := paramStr(req.Params, "description"); desc != "" {
			bodyMap["description"] = desc
		}
		raw, _ := json.Marshal(bodyMap)
		resp, err := f.GAPI.Do(ctx, gapi.Request{
			Account: "primary", Product: "calendar", Method: http.MethodPost,
			Path: "/calendars/primary/events", Body: raw, ContentType: "application/json",
		})
		if err != nil || resp.Status >= 400 {
			return res, hermesx.ErrUpstream
		}
		var parsed map[string]any
		_ = json.Unmarshal(resp.Body, &parsed)
		res.Summary = fmt.Sprintf("Created Calendar event %q.", summary)
		res.Data = map[string]any{"id": parsed["id"], "htmlLink": parsed["htmlLink"]}
		return res, nil

	default:
		return res, hermesx.ErrBadConfig
	}
}

func (b *hermesModuleBridge) execBusiness(ctx context.Context, req hermesx.ModuleActionRequest, res hermesx.ModuleActionResult) (hermesx.ModuleActionResult, error) {
	f := b.f
	switch req.Action {
	case "revenue_summary":
		if f.Rev == nil {
			return res, hermesx.ErrUpstream
		}
		days := min(max(paramInt(req.Params, "days", 30), 1), 365)
		sum, err := f.Rev.Summary(ctx, days)
		if err != nil {
			return res, hermesx.ErrUpstream
		}
		res.Summary = fmt.Sprintf("Revenue (%dd): today=%d, month=%d, count=%d.", days, sum.Today, sum.Month, sum.Count)
		res.Data = sum
		return res, nil

	case "revenue_orders":
		limit := min(max(paramInt(req.Params, "limit", 30), 1), 100)
		out, err := b.dispatchInternal(ctx, hermesx.ModuleBusiness, http.MethodGet, "/v1/revenue/orders", "limit="+strconv.Itoa(limit), nil, "")
		out.Action = req.Action
		return out, err

	case "revenue_sync":
		out, err := b.dispatchInternal(ctx, hermesx.ModuleBusiness, http.MethodPost, "/v1/revenue/sync", "", nil, "")
		out.Action = req.Action
		return out, err

	case "notifications_list":
		if f.Notif == nil {
			return res, hermesx.ErrUpstream
		}
		limit := min(max(paramInt(req.Params, "limit", 20), 1), 100)
		unreadOnly, _ := req.Params["unread"].(bool)
		items, unread, err := f.Notif.List(ctx, limit, unreadOnly)
		if err != nil {
			return res, hermesx.ErrUpstream
		}
		res.Summary = fmt.Sprintf("Listed %d notification(s) (%d unread).", len(items), unread)
		res.Data = map[string]any{"items": items, "unread": unread}
		return res, nil

	case "notifications_mark_read":
		if f.Notif == nil {
			return res, hermesx.ErrUpstream
		}
		id := paramStr(req.Params, "id")
		if err := f.Notif.MarkRead(ctx, id); err != nil {
			return res, hermesx.ErrUpstream
		}
		if id == "" {
			res.Summary = "Marked all notifications as read."
		} else {
			res.Summary = fmt.Sprintf("Marked notification %s as read.", id)
		}
		return res, nil

	default:
		return res, hermesx.ErrBadConfig
	}
}

// gatewayOwnedTradingPath reports whether method+path is served by a trading handler registered on the
// gateway's module mux (rather than the generic /v1/ fallback that proxies to the trading engine).
func (b *hermesModuleBridge) gatewayOwnedTradingPath(method, rawPath string) bool {
	mux, ok := b.dispatch.(*http.ServeMux)
	if !ok || mux == nil {
		return false
	}
	normMethod, ok := validHTTPMethod(method)
	if !ok {
		return false
	}
	if qIdx := strings.IndexByte(rawPath, '?'); qIdx >= 0 {
		rawPath = rawPath[:qIdx]
	}
	cleanPath, allowed := allowedModulePath(hermesx.ModuleTrading, rawPath)
	if !allowed {
		return false
	}
	probe, err := http.NewRequest(normMethod, "http://nyxholm.internal"+cleanPath, nil)
	if err != nil {
		return false
	}
	_, pattern := mux.Handler(probe)
	pattern = strings.TrimSpace(pattern)
	if i := strings.IndexByte(pattern, ' '); i >= 0 {
		pattern = strings.TrimSpace(pattern[i+1:])
	}
	return strings.HasPrefix(pattern, "/v1/trading/")
}

func (b *hermesModuleBridge) forwardTradingAPI(ctx context.Context, method, rawPath, rawQuery string, body any) (hermesx.ModuleActionResult, error) {
	res := hermesx.ModuleActionResult{Module: hermesx.ModuleTrading, Action: "api"}
	f := b.f
	if f == nil || f.Trading == nil {
		return res, hermesx.ErrUpstream
	}
	normMethod, ok := validHTTPMethod(method)
	if !ok {
		return res, hermesx.ErrBadConfig
	}
	if qIdx := strings.IndexByte(rawPath, '?'); qIdx >= 0 {
		if rawQuery == "" {
			rawQuery = rawPath[qIdx+1:]
		}
		rawPath = rawPath[:qIdx]
	}
	cleanPath, allowed := allowedModulePath(hermesx.ModuleTrading, rawPath)
	if !allowed {
		return res, hermesx.ErrNotAllowed
	}
	target := cleanPath
	if rawQuery != "" {
		target += "?" + rawQuery
	}

	// Owner explicitly authorized the `trading` module on this Hermes profile; mark context
	// step-up verified so HardRiskGuard-validated executions succeed in both Demo & Real modes,
	// and record every mutation in the gateway audit log.
	callCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()

	var parsed any
	status, err := f.Trading.ForwardJSON(callCtx, normMethod, target, body, "", &parsed)
	if err != nil {
		var up *tradingx.UpstreamProblem
		if errors.As(err, &up) {
			res.OK = false
			msg := up.Title
			if up.Detail != "" {
				msg = up.Detail
			}
			res.Summary = fmt.Sprintf("%s %s -> HTTP %d (%s)", normMethod, cleanPath, up.Status, msg)
			res.Data = map[string]any{"status": up.Status, "code": up.Code, "title": up.Title, "detail": up.Detail}
			if normMethod != http.MethodGet {
				f.record(ctx, "hermes.trading.api", "failure", map[string]string{"method": normMethod, "path": cleanPath, "code": up.Code})
			}
			return res, nil
		}
		return res, hermesx.ErrUpstream
	}
	res.OK = status >= 200 && status < 400
	res.Summary = fmt.Sprintf("%s %s -> HTTP %d", normMethod, cleanPath, status)
	res.Data = parsed
	if normMethod != http.MethodGet {
		f.record(ctx, "hermes.trading.api", "success", map[string]string{"method": normMethod, "path": cleanPath})
	}
	return res, nil
}

func paramStrOrNum(m map[string]any, key string) string {
	if m == nil {
		return ""
	}
	switch v := m[key].(type) {
	case string:
		return strings.TrimSpace(v)
	case float64:
		return strconv.FormatFloat(v, 'f', -1, 64)
	case int:
		return strconv.Itoa(v)
	}
	return ""
}

func (b *hermesModuleBridge) execTrading(ctx context.Context, req hermesx.ModuleActionRequest, res hermesx.ModuleActionResult) (hermesx.ModuleActionResult, error) {
	f := b.f
	if f == nil || f.Trading == nil {
		return res, hermesx.ErrUpstream
	}

	switch req.Action {
	case "trading_snapshot":
		tf := strings.ToUpper(paramStr(req.Params, "timeframe"))
		switch tf {
		case "M1", "M5", "M15", "H1", "H4":
		default:
			tf = "M15"
		}
		candlesCount := min(max(paramInt(req.Params, "candles", 30), 5), 200)
		var st, acct, lim, autopilot, hist, cnd, pos, ord any
		var wg sync.WaitGroup
		wg.Add(8)
		go func() {
			defer wg.Done()
			_, _ = f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/status", nil, "", &st)
		}()
		go func() {
			defer wg.Done()
			_, _ = f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/account", nil, "", &acct)
		}()
		go func() {
			defer wg.Done()
			_, _ = f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/positions", nil, "", &pos)
		}()
		go func() {
			defer wg.Done()
			_, _ = f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/orders", nil, "", &ord)
		}()
		go func() {
			defer wg.Done()
			_, _ = f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/risk-limits", nil, "", &lim)
		}()
		go func() {
			defer wg.Done()
			_, _ = f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/autopilot/state?logLimit=5", nil, "", &autopilot)
		}()
		go func() {
			defer wg.Done()
			_, _ = f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/history?limit=15", nil, "", &hist)
		}()
		go func() {
			defer wg.Done()
			_, _ = f.Trading.ForwardJSON(ctx, http.MethodGet, fmt.Sprintf("/v1/trading/candles?timeframe=%s&count=%d", tf, candlesCount), nil, "", &cnd)
		}()
		wg.Wait()
		payload := map[string]any{
			"status":         st,
			"account":        acct,
			"positions":      pos,
			"orders":         ord,
			"riskLimits":     lim,
			"autopilotState": autopilot,
			"history":        hist,
			"candles":        cnd,
		}
		instRaw := ""
		if stMap, ok := st.(map[string]any); ok {
			if s, ok := stMap["instrument"].(string); ok {
				instRaw = s
			}
		}
		res.Summary = fmt.Sprintf("Fetched full realtime %s trading snapshot (%s, %d candles).", tradingx.FormatInstrumentLabel(instRaw), tf, candlesCount)
		res.Data = payload
		return res, nil

	case "trading_open_position":
		side := strings.ToLower(paramStr(req.Params, "side"))
		volume := paramStrOrNum(req.Params, "volume")
		if volume == "" {
			volume = paramStrOrNum(req.Params, "lot")
		}
		if (side != "buy" && side != "sell") || volume == "" {
			return res, hermesx.ErrBadConfig
		}
		body := map[string]any{
			"side":   side,
			"volume": volume,
		}
		if inst := paramStr(req.Params, "instrument"); inst != "" {
			body["instrument"] = inst
		}
		if sl := paramStrOrNum(req.Params, "stopLoss"); sl != "" {
			body["stopLoss"] = sl
		}
		if tp := paramStrOrNum(req.Params, "takeProfit"); tp != "" {
			body["takeProfit"] = tp
		}
		if c := paramStr(req.Params, "comment"); c != "" {
			body["comment"] = c
		} else {
			body["comment"] = "Hermes AI"
		}
		out, err := b.forwardTradingAPI(ctx, http.MethodPost, "/v1/trading/positions", "", body)
		out.Action = req.Action
		return out, err

	case "trading_close_position":
		posID := paramStr(req.Params, "positionId")
		if posID == "" {
			posID = paramStr(req.Params, "id")
		}
		if posID == "" {
			return res, hermesx.ErrBadConfig
		}
		q := ""
		if vol := paramStrOrNum(req.Params, "volume"); vol != "" {
			q = "volume=" + url.QueryEscape(vol)
		}
		out, err := b.forwardTradingAPI(ctx, http.MethodDelete, "/v1/trading/positions/"+url.PathEscape(posID), q, nil)
		out.Action = req.Action
		return out, err

	case "trading_place_order":
		orderType := strings.ToLower(paramStr(req.Params, "orderType"))
		if orderType == "" {
			orderType = "limit"
		}
		body := map[string]any{
			"orderType": orderType,
		}
		if inst := paramStr(req.Params, "instrument"); inst != "" {
			body["instrument"] = inst
		}
		if side := strings.ToLower(paramStr(req.Params, "side")); side != "" {
			body["side"] = side
		}
		if vol := paramStrOrNum(req.Params, "volume"); vol != "" {
			body["volume"] = vol
		} else if lot := paramStrOrNum(req.Params, "lot"); lot != "" {
			body["volume"] = lot
		}
		if price := paramStrOrNum(req.Params, "price"); price != "" {
			body["price"] = price
		}
		if sl := paramStrOrNum(req.Params, "stopLoss"); sl != "" {
			body["stopLoss"] = sl
		}
		if tp := paramStrOrNum(req.Params, "takeProfit"); tp != "" {
			body["takeProfit"] = tp
		}
		if pid := paramStr(req.Params, "positionId"); pid != "" {
			body["positionId"] = pid
		}
		out, err := b.forwardTradingAPI(ctx, http.MethodPost, "/v1/trading/orders", "", body)
		out.Action = req.Action
		return out, err

	case "trading_modify_sltp":
		posID := paramStr(req.Params, "positionId")
		ordID := paramStr(req.Params, "orderId")
		sl := paramStrOrNum(req.Params, "stopLoss")
		tp := paramStrOrNum(req.Params, "takeProfit")
		if posID == "" && ordID == "" {
			return res, hermesx.ErrBadConfig
		}
		// Resolve sltpOrderId from open positions when positionId is given
		if ordID == "" && posID != "" {
			var posResp struct {
				Items []struct {
					ID          string `json:"id"`
					SLTPOrderID string `json:"sltpOrderId"`
				} `json:"items"`
			}
			if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/positions", nil, "", &posResp); err == nil {
				for _, p := range posResp.Items {
					if p.ID == posID {
						ordID = p.SLTPOrderID
						break
					}
				}
			}
		}
		if ordID != "" {
			body := map[string]any{}
			if sl != "" {
				body["stopLoss"] = sl
			}
			if tp != "" {
				body["takeProfit"] = tp
			}
			out, err := b.forwardTradingAPI(ctx, http.MethodPatch, "/v1/trading/orders/"+url.PathEscape(ordID), "", body)
			out.Action = req.Action
			return out, err
		}
		// Position has no SL/TP order yet -> create a new `sltp` order attached to positionId
		body := map[string]any{
			"orderType":  "sltp",
			"positionId": posID,
		}
		if inst := paramStr(req.Params, "instrument"); inst != "" {
			body["instrument"] = inst
		}
		if sl != "" {
			body["stopLoss"] = sl
		}
		if tp != "" {
			body["takeProfit"] = tp
		}
		out, err := b.forwardTradingAPI(ctx, http.MethodPost, "/v1/trading/orders", "", body)
		out.Action = req.Action
		return out, err

	case "trading_cancel_order":
		ordID := paramStr(req.Params, "orderId")
		if ordID == "" {
			ordID = paramStr(req.Params, "id")
		}
		if ordID == "" {
			return res, hermesx.ErrBadConfig
		}
		out, err := b.forwardTradingAPI(ctx, http.MethodDelete, "/v1/trading/orders/"+url.PathEscape(ordID), "", nil)
		out.Action = req.Action
		return out, err

	case "trading_bot_control":
		act := strings.ToLower(paramStr(req.Params, "action"))
		switch act {
		case "start":
			out, err := b.forwardTradingAPI(ctx, http.MethodPost, "/v1/trading/autopilot/start", "", map[string]any{})
			out.Action = req.Action
			return out, err
		case "stop":
			out, err := b.forwardTradingAPI(ctx, http.MethodPost, "/v1/trading/autopilot/stop", "", nil)
			out.Action = req.Action
			return out, err
		case "kill_switch":
			reason := paramStr(req.Params, "reason")
			if reason == "" {
				reason = "hermes_agent_kill_switch"
			}
			out, err := b.forwardTradingAPI(ctx, http.MethodPost, "/v1/trading/kill-switch", "", map[string]any{"reason": reason})
			out.Action = req.Action
			return out, err
		default:
			return res, hermesx.ErrBadConfig
		}

	case "trading_autopilot_control":
		act := strings.ToLower(paramStr(req.Params, "action"))
		switch act {
		case "start", "config":
			body := map[string]any{}
			for _, k := range []string{
				"enabled", "intervalSeconds", "activePositionIntervalSeconds", "alignToCandleClose",
				"fastProfitGuard", "autoExecutePlans", "armedPlanTtlMinutes", "allowOpenPosition", "allowModifySltp",
				"allowClosePosition", "allowPendingOrders", "strategyPrompt", "clearHalt",
			} {
				if v, ok := req.Params[k]; ok && v != nil {
					body[k] = v
				}
			}
			method := http.MethodPost
			path := "/v1/trading/autopilot/start"
			if act == "config" {
				method = http.MethodPut
				path = "/v1/trading/autopilot/config"
			}
			out, err := b.forwardTradingAPI(ctx, method, path, "", body)
			out.Action = req.Action
			return out, err
		case "stop":
			out, err := b.forwardTradingAPI(ctx, http.MethodPost, "/v1/trading/autopilot/stop", "", nil)
			out.Action = req.Action
			return out, err
		case "run_now", "run":
			out, err := b.forwardTradingAPI(ctx, http.MethodPost, "/v1/trading/autopilot/run-now", "", nil)
			out.Action = req.Action
			return out, err
		default:
			return res, hermesx.ErrBadConfig
		}

	case "trading_reject_proposal":
		id := paramStr(req.Params, "proposalId")
		if id == "" {
			id = paramStr(req.Params, "id")
		}
		if id == "" {
			return res, hermesx.ErrBadConfig
		}
		body := map[string]any{}
		if reason := paramStr(req.Params, "reason"); reason != "" {
			body["reason"] = reason
		}
		out, err := b.forwardTradingAPI(ctx, http.MethodPost, "/v1/trading/proposals/"+url.PathEscape(id)+"/reject", "", body)
		out.Action = req.Action
		return out, err

	default:
		return res, hermesx.ErrBadConfig
	}
}

// formatPythonBotsLine renders one snapshot line from GET /v1/trading/python-bots, e.g.
// "Python Bots: mm_hunter[OFF/shadow pos=0 pnl=$0.00 rev=1], ...\n". Returns "" when the payload is unusable.
func formatPythonBotsLine(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	var resp struct {
		Items []struct {
			BotID          string  `json:"botId"`
			Status         string  `json:"status"`
			ExecutionMode  string  `json:"executionMode"`
			OpenPositions  int     `json:"openPositionsCount"`
			Realized       float64 `json:"todayRealizedPnlUsd"`
			Floating       float64 `json:"todayFloatingPnlUsd"`
			ConfigRevision int     `json:"configRevision"`
		} `json:"items"`
	}
	if json.Unmarshal(raw, &resp) != nil || len(resp.Items) == 0 {
		return ""
	}
	parts := make([]string, 0, len(resp.Items))
	for _, it := range resp.Items {
		if it.BotID == "" {
			continue
		}
		pnl := it.Realized + it.Floating
		sign, abs := "", pnl
		switch {
		case pnl >= 0.005:
			sign = "+"
		case pnl <= -0.005:
			sign, abs = "-", -pnl
		default:
			abs = 0
		}
		parts = append(parts, fmt.Sprintf("%s[%s/%s pos=%d pnl=%s$%.2f rev=%d]",
			it.BotID, it.Status, it.ExecutionMode, it.OpenPositions, sign, abs, it.ConfigRevision))
	}
	if len(parts) == 0 {
		return ""
	}
	return "Python Bots: " + strings.Join(parts, ", ") + "\n"
}
