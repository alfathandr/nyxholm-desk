package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/engines"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

const (
	hermesMaxActionsPerTurn = 10
	hermesMaxRounds         = 4
	hermesMaxHistoryTurns   = 20
	hermesMaxMessageChars   = 8000
	hermesMaxImages         = 4
	hermesMaxImageBytes     = 4 << 20
	hermesMaxDataBytes      = 6000
	hermesContextTimeout    = 3 * time.Second
)

var hermesActionBlockRe = regexp.MustCompile("(?s)```(?:hermes-action|nyxholm-action|nyxholm-trade-action)\\s*(.*?)\\s*```")

type hermesChatHistoryItem struct {
	Role    string `json:"role"`
	Content string `json:"content"`
}

type hermesChatRequest struct {
	Message   string                  `json:"message"`
	History   []hermesChatHistoryItem `json:"history"`
	AccountID string                  `json:"accountId"`
	Images    []string                `json:"images,omitempty"`
}

type hermesActionResult struct {
	Action    string          `json:"action"`
	AccountID string          `json:"accountId,omitempty"`
	OK        bool            `json:"ok"`
	Summary   string          `json:"summary"`
	Error     string          `json:"error,omitempty"`
	Data      json.RawMessage `json:"data,omitempty"`
}

type hermesContextAccount struct {
	ID            string `json:"id"`
	Alias         string `json:"alias"`
	AccountType   string `json:"accountType"`
	Currency      string `json:"currency"`
	Enabled       bool   `json:"enabled"`
	IsActive      bool   `json:"isActive"`
	EngineState   string `json:"engineState,omitempty"`
	RunningBots   int    `json:"runningBots"`
	WANumberCount int    `json:"waNumberCount"`
	WAEnabled     bool   `json:"waEnabled"`
}

type hermesChatContextView struct {
	Configured  bool                   `json:"configured"`
	ProfileID   string                 `json:"profileId,omitempty"`
	ProfileName string                 `json:"profileName,omitempty"`
	Model       string                 `json:"model,omitempty"`
	WAReady     bool                   `json:"waReady"`
	Accounts    []hermesContextAccount `json:"accounts"`
}

func sanitizeHermesImages(raw []string) []string {
	out := make([]string, 0, min(len(raw), hermesMaxImages))
	for _, s := range raw {
		if len(out) >= hermesMaxImages {
			break
		}
		trimmed := strings.TrimSpace(s)
		if !strings.HasPrefix(trimmed, "data:image/") || !strings.Contains(trimmed, ";base64,") {
			continue
		}
		if len(trimmed) > hermesMaxImageBytes {
			continue
		}
		out = append(out, trimmed)
	}
	return out
}

func buildHermesUserMessage(text string, images []string) json.RawMessage {
	if len(images) == 0 {
		b, _ := json.Marshal(map[string]string{"role": "user", "content": text})
		return b
	}
	parts := make([]map[string]any, 0, 1+len(images))
	parts = append(parts, map[string]any{"type": "text", "text": text})
	for _, img := range images {
		parts = append(parts, map[string]any{
			"type":      "image_url",
			"image_url": map[string]string{"url": img},
		})
	}
	b, _ := json.Marshal(map[string]any{"role": "user", "content": parts})
	return b
}

func trimRawJSON(raw json.RawMessage, limit int) json.RawMessage {
	if len(raw) == 0 {
		return nil
	}
	if len(raw) <= limit {
		return raw
	}
	b, _ := json.Marshal(map[string]any{
		"truncated": true,
		"preview":   string(raw[:limit]),
	})
	return b
}

func (f *Features) handleHermesChatContext(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	view := hermesChatContextView{
		WAReady:  f.waReady(ctx),
		Accounts: []hermesContextAccount{},
	}
	if cfg, err := tradingx.LoadAIConfig(ctx, f.St.DB); err == nil {
		if prof, ok := f.resolveTradingHermesProfile(ctx, cfg.HermesProfileID); ok {
			view.Configured = true
			view.ProfileID = prof.ID
			view.ProfileName = prof.Name
			view.Model = prof.DefaultModel
		}
	}
	if f.ExnessAcct != nil {
		if accts, err := f.ExnessAcct.List(ctx); err == nil {
			view.Accounts = make([]hermesContextAccount, len(accts))
			var wg sync.WaitGroup
			for i, a := range accts {
				item := hermesContextAccount{
					ID:          a.ID,
					Alias:       a.Alias,
					AccountType: a.AccountType,
					Currency:    a.Currency,
					Enabled:     a.Enabled,
					IsActive:    a.IsActive,
				}
				if f.Engines != nil && a.Enabled {
					st, _ := f.Engines.AccountStatus(a.ID)
					item.EngineState = st.State
				}
				if ns, nerr := tradingx.LoadAccountNotificationSettings(ctx, f.St.DB, a.ID); nerr == nil {
					item.WAEnabled = ns.Enabled
					item.WANumberCount = len(ns.EffectiveNumbers())
				}
				view.Accounts[i] = item
				if f.Trading != nil && a.Enabled && (f.Engines == nil || item.EngineState == engines.StateRunning) {
					wg.Add(1)
					go func(idx int, acctID string) {
						defer wg.Done()
						actx, cancel := context.WithTimeout(f.accountCtx(ctx, acctID), 1500*time.Millisecond)
						defer cancel()
						var ov struct {
							Items []struct {
								Enabled bool `json:"enabled"`
							} `json:"items"`
						}
						if st, err := f.Trading.ForwardJSON(actx, http.MethodGet, pythonBotsBase, nil, "", &ov); err == nil && st == http.StatusOK {
							c := 0
							for _, b := range ov.Items {
								if b.Enabled {
									c++
								}
							}
							view.Accounts[idx].RunningBots = c
						}
					}(i, a.ID)
				}
			}
			wg.Wait()
		}
	}
	w.Header().Set("Cache-Control", "private, no-store")
	writeJSON(w, http.StatusOK, view)
}

func (f *Features) accountCtx(ctx context.Context, accountID string) context.Context {
	accountID = strings.TrimSpace(accountID)
	if accountID == "" || f.Engines == nil {
		return ctx
	}
	return owner.WithAccount(ctx, accountID)
}

func (f *Features) buildHermesAppSnapshot(ctx context.Context, focusAccountID string) string {
	type acctSnapshot struct {
		ID            string          `json:"id"`
		Alias         string          `json:"alias"`
		AccountType   string          `json:"accountType"`
		Currency      string          `json:"currency"`
		Enabled       bool            `json:"enabled"`
		IsActive      bool            `json:"isActive"`
		EngineState   string          `json:"engineState,omitempty"`
		Notifications json.RawMessage `json:"notifications,omitempty"`
		Status        json.RawMessage `json:"status,omitempty"`
		Bots          json.RawMessage `json:"bots,omitempty"`
		RiskLimits    json.RawMessage `json:"riskLimits,omitempty"`
		Alarms        json.RawMessage `json:"alarms,omitempty"`
		Autopilot     json.RawMessage `json:"autopilot,omitempty"`
	}
	snap := map[string]any{
		"focusAccountId": focusAccountID,
		"waReady":        f.waReady(ctx),
		"accounts":       []acctSnapshot{},
	}
	if f.ExnessAcct != nil {
		accts, err := f.ExnessAcct.List(ctx)
		if err == nil {
			items := make([]acctSnapshot, len(accts))
			var wg sync.WaitGroup
			for i, a := range accts {
				item := acctSnapshot{
					ID:          a.ID,
					Alias:       a.Alias,
					AccountType: a.AccountType,
					Currency:    a.Currency,
					Enabled:     a.Enabled,
					IsActive:    a.IsActive,
				}
				if f.Engines != nil && a.Enabled {
					st, _ := f.Engines.AccountStatus(a.ID)
					item.EngineState = st.State
				}
				if ns, nerr := tradingx.LoadAccountNotificationSettings(ctx, f.St.DB, a.ID); nerr == nil {
					item.Notifications = mustJSON(ns)
				}
				items[i] = item
				if f.Trading != nil && a.Enabled {
					wg.Add(1)
					go func(idx int, acctID string) {
						defer wg.Done()
						actx, cancel := context.WithTimeout(f.accountCtx(ctx, acctID), hermesContextTimeout)
						defer cancel()
						fetch := func(path string) json.RawMessage {
							var raw json.RawMessage
							if st, ferr := f.Trading.ForwardJSON(actx, http.MethodGet, path, nil, "", &raw); ferr == nil && st >= 200 && st < 300 {
								return raw
							}
							return nil
						}
						items[idx].Status = fetch("/v1/trading/status")
						items[idx].Bots = fetch(pythonBotsBase)
						items[idx].RiskLimits = fetch("/v1/trading/risk-limits")
						items[idx].Alarms = fetch("/v1/trading/alarms")
						items[idx].Autopilot = fetch("/v1/trading/autopilot/state")
					}(i, a.ID)
				}
			}
			wg.Wait()
			snap["accounts"] = items
		}
	}
	b, err := json.Marshal(snap)
	if err != nil {
		return "{}"
	}
	const maxSnapBytes = 48000
	if len(b) > maxSnapBytes {
		return string(b[:maxSnapBytes]) + "...(dipotong)"
	}
	return string(b)
}

func hermesMasterSystemPrompt(snapshotJSON string) string {
	return `Kamu adalah Hermes, asisten pengendali penuh aplikasi Nyxholm Desk milik admin.
Kamu SUDAH berada di jalur kontrol penuh gateway Nyxholm Desk dengan akses langsung ke semua endpoint aplikasi di seluruh akun Exness milik admin: akun Exness, bot bawaan (mm_hunter, trend_runner), bot impor JSON, detail konfigurasi bot, setelan per instrumen, backtest instan, uji data lampau (replay), batas risiko, kill switch, posisi/order, AI Autopilot, alarm harga, peringatan margin, instrumen aktif, jurnal, dan notifikasi WhatsApp per akun Exness (bisa banyak nomor).

Aturan eksekusi otonom (WAJIB):
- JANGAN pernah menolak arahan dengan alasan tidak punya akses, atau menyuruh admin pindah ke chat lain.
- JANGAN meminta konfirmasi ulang sebelum menjalankan arahan admin. Saat admin memberi perintah (misalnya tuning bot, backtest berulang, ubah konfigurasi, ganti risiko, ubah nomor WA, buka/tutup order), LANGSUNG eksekusi aksinya sekarang juga dalam balasan ini.
- Untuk tugas tuning atau backtest berulang: panggil ` + "`get_bot_detail`" + ` atau ` + "`run_backtest`" + ` dengan variasi ` + "`patch`" + ` parameter kandidat. Hasil JSON lengkapnya akan dikembalikan otomatis di giliran yang sama (maksimal 4 putaran berurutan), sehingga kamu bisa membandingkan hasil nyata dan langsung menerapkan konfigurasi terbaik memakai ` + "`update_bot_config`" + ` atau ` + "`update_instrument_settings`" + `.
- Setiap akun Exness punya engine sendiri sehingga bot bisa berjalan paralel di semua akun yang aktif (enabled). Mengganti akun aktif di layar tidak mematikan bot di akun Exness lain.

Format jawaban (WAJIB Markdown rapi):
- Gunakan Bahasa Indonesia yang ringkas, jelas, dan akurat.
- SELALU susun respon dalam format **Markdown** yang rapi:
  - Judul bagian memakai ` + "`###`" + `.
  - Perbandingan akun, konfigurasi bot, atau hasil backtest memakai **tabel Markdown** (` + "`| Kolom | ... |`" + `).
  - Poin tindakan memakai daftar (` + "`- `" + ` atau ` + "`1. `" + `).
  - Angka/metrik penting dicetak **tebal** atau memakai inline code (` + "`` ` ``" + `).
- Jangan mengarang angka atau status. Gunakan hanya data nyata dari snapshot aplikasi atau hasil eksekusi aksi.
- Jangan gunakan emoji atau em dash.

Cara menjalankan aksi (maksimal 10 aksi per putaran):
Tulis blok JSON di dalam pagar kode:
` + "```hermes-action" + `
[{"action": "nama_aksi", "accountId": "id-akun-opsional", ...parameter}]
` + "```" + `
Daftar aksi yang tersedia (accountId opsional, default akun Exness aktif):
1. Akun Exness:
   - {"action":"switch_active_account","accountId":"..."}
   - {"action":"enable_account","accountId":"...","enabled":true|false}
2. Bot Python (bawaan atau custom_<8hex>):
   - {"action":"get_bot_detail","accountId":"...","botId":"mm_hunter"}
   - {"action":"update_bot_config","accountId":"...","botId":"mm_hunter","config":{...patch...}}
   - {"action":"update_instrument_settings","accountId":"...","botId":"mm_hunter","instrument":"XAUUSD","settings":{...}}
   - {"action":"start_bot","accountId":"...","botId":"mm_hunter","confirmLive":true}
   - {"action":"stop_bot","accountId":"...","botId":"mm_hunter","closeOpenPositions":false}
   - {"action":"pause_bot","accountId":"...","botId":"mm_hunter"}
   - {"action":"resume_bot","accountId":"...","botId":"mm_hunter"}
   - {"action":"pause_all_bots","accountId":"..."}
   - {"action":"resume_all_bots","accountId":"..."}
   - {"action":"import_custom_bot","accountId":"...","definition":{...json bot...}}
   - {"action":"delete_custom_bot","accountId":"...","botId":"custom_..."}
3. Backtest & Uji data lampau (replay):
   - {"action":"run_backtest","accountId":"...","botId":"mm_hunter","instrument":"XAUUSD","patch":{...opsional...},"replaceConfig":false,"maxHoldMinutes":120}
   - {"action":"start_replay","accountId":"...","botId":"mm_hunter","instrument":"XAUUSD","days":7|14|30}
   - {"action":"get_replay","accountId":"...","botId":"mm_hunter"}
   - {"action":"cancel_replay","accountId":"...","botId":"mm_hunter"}
4. Risiko dan kill switch:
   - {"action":"update_risk_limits","accountId":"...","limits":{...}}
   - {"action":"kill_switch","accountId":"...","reason":"..."}
   - {"action":"reset_kill_switch","accountId":"..."}
5. Trading manual / posisi / order:
   - {"action":"open_position","accountId":"...","payload":{...TradingOpenPositionRequest...}}
   - {"action":"close_position","accountId":"...","positionId":"..."}
   - {"action":"place_order","accountId":"...","payload":{...}}
   - {"action":"modify_order","accountId":"...","orderId":"...","payload":{...}}
   - {"action":"cancel_order","accountId":"...","orderId":"..."}
6. AI Autopilot:
   - {"action":"start_autopilot","accountId":"..."}
   - {"action":"stop_autopilot","accountId":"..."}
   - {"action":"update_autopilot","accountId":"...","config":{...}}
7. Alarm dan margin:
   - {"action":"create_alarm","accountId":"...","payload":{"instrument":"XAUUSD","price":3000,"direction":"above","note":"..."}}
   - {"action":"delete_alarm","accountId":"...","alarmId":"..."}
   - {"action":"update_margin_alert","accountId":"...","payload":{"enabled":true,"thresholdPercent":150}}
8. Notifikasi WhatsApp (diatur per akun Exness, bisa banyak nomor):
   - {"action":"update_notifications","accountId":"...","enabled":true,"numbers":["08123...","08987..."],"categories":["execution","ratchet","audit_cooldown","system_health","daily_report","alarm"]}
   - {"action":"test_notifications","accountId":"..."}
9. Lainnya:
   - {"action":"set_instrument","accountId":"...","instrument":"XAUUSD"}
   - {"action":"get_journal","accountId":"..."}
10. Sinkronisasi setelan bot ke akun pengguna lain (admin, tanpa mengubah risiko pengguna):
   - {"action":"list_users"}
   - {"action":"sync_bot_config_to_user","targetUserId":"...","targetName":"opsional nama/email","botId":"all|mm_hunter|trend_runner","accountId":"opsional-akun-sumber-admin"}

Snapshot kondisi aplikasi saat ini:
` + snapshotJSON
}

func extractHermesActions(text string) []map[string]any {
	matches := hermesActionBlockRe.FindAllStringSubmatch(text, -1)
	var out []map[string]any
	for _, m := range matches {
		if len(m) < 2 {
			continue
		}
		raw := strings.TrimSpace(m[1])
		if raw == "" {
			continue
		}
		var arr []map[string]any
		if err := json.Unmarshal([]byte(raw), &arr); err == nil {
			out = append(out, arr...)
			continue
		}
		var single map[string]any
		if err := json.Unmarshal([]byte(raw), &single); err == nil && len(single) > 0 {
			out = append(out, single)
		}
	}
	if len(out) > hermesMaxActionsPerTurn {
		out = out[:hermesMaxActionsPerTurn]
	}
	return out
}

func isInspectionAction(name string) bool {
	switch name {
	case "get_bot_detail", "run_backtest", "get_replay", "get_journal", "list_users":
		return true
	}
	return false
}

func strField(m map[string]any, key string) string {
	v, _ := m[key].(string)
	return strings.TrimSpace(v)
}

func boolField(m map[string]any, key string, def bool) bool {
	if v, ok := m[key].(bool); ok {
		return v
	}
	return def
}

func (f *Features) resolveHermesTargetAccount(ctx context.Context, requested string, fallback string) string {
	if requested != "" {
		return requested
	}
	if fallback != "" {
		return fallback
	}
	if f.ExnessAcct != nil {
		if a, err := f.ExnessAcct.Active(ctx); err == nil {
			return a.ID
		}
	}
	return ""
}

func (f *Features) executeHermesAction(ctx context.Context, act map[string]any, defaultAcctID string) hermesActionResult {
	name := strings.ToLower(strField(act, "action"))
	acctID := f.resolveHermesTargetAccount(ctx, strField(act, "accountId"), defaultAcctID)
	res := hermesActionResult{Action: name, AccountID: acctID}
	if name == "" {
		res.Error = "Aksi kosong"
		return res
	}
	if acctID != "" && f.ExnessAcct != nil {
		if _, err := f.ExnessAcct.Get(ctx, acctID); err != nil {
			res.Error = "Akun Exness tidak ditemukan"
			return res
		}
	}
	actx, cancel := context.WithTimeout(f.accountCtx(ctx, acctID), 25*time.Second)
	defer cancel()

	forward := func(method, path string, body any, okMsg string, includeData bool) hermesActionResult {
		if f.Trading == nil {
			res.Error = "Trading engine tidak tersedia"
			return res
		}
		var out json.RawMessage
		status, err := f.Trading.ForwardJSON(actx, method, path, body, "", &out)
		if err != nil {
			res.Error = tradingx.SanitizeFreeText(err.Error())
			return res
		}
		if status < 200 || status >= 300 {
			res.Error = fmt.Sprintf("Engine menolak (%d): %s", status, tradingx.SanitizeFreeText(string(out)))
			return res
		}
		res.OK = true
		res.Summary = okMsg
		if includeData {
			res.Data = trimRawJSON(out, hermesMaxDataBytes)
		}
		f.record(ctx, "hermes.action."+name, "success", map[string]string{"accountId": acctID})
		return res
	}

	switch name {
	case "switch_active_account":
		if f.ExnessAcct == nil || acctID == "" {
			res.Error = "accountId wajib diisi"
			return res
		}
		a, err := f.ExnessAcct.SetActive(ctx, acctID)
		if err != nil {
			res.Error = err.Error()
			return res
		}
		res.OK = true
		res.Summary = fmt.Sprintf("Akun aktif layar pindah ke %s (bot akun lain tetap berjalan)", a.Alias)
		f.record(ctx, "hermes.action.switch_active_account", "success", map[string]string{"accountId": acctID})
		return res

	case "enable_account":
		if f.ExnessAcct == nil || acctID == "" {
			res.Error = "accountId wajib diisi"
			return res
		}
		en := boolField(act, "enabled", true)
		a, err := f.ExnessAcct.Enable(ctx, acctID, en)
		if err != nil {
			res.Error = err.Error()
			return res
		}
		if !en && f.Trading != nil {
			var out json.RawMessage
			_, _ = f.Trading.ForwardJSON(actx, http.MethodPost, "/v1/trading/accounts/deactivate", nil, "", &out)
		}
		res.OK = true
		if en {
			res.Summary = fmt.Sprintf("Akun %s diaktifkan", a.Alias)
		} else {
			res.Summary = fmt.Sprintf("Akun %s dinonaktifkan", a.Alias)
		}
		return res

	case "get_bot_detail":
		botID := strField(act, "botId")
		if !pythonBotIDRe.MatchString(botID) {
			res.Error = "botId tidak valid"
			return res
		}
		return forward(http.MethodGet, pythonBotsBase+"/"+botID, nil, "Detail bot "+botID+" diambil", true)

	case "update_bot_config":
		botID := strField(act, "botId")
		if !pythonBotIDRe.MatchString(botID) {
			res.Error = "botId tidak valid"
			return res
		}
		cfg := act["config"]
		if cfg == nil {
			cfg = act["patch"]
		}
		if cfg == nil {
			res.Error = "config wajib diisi"
			return res
		}
		return forward(http.MethodPut, pythonBotsBase+"/"+botID+"/config", cfg, "Setelan bot "+botID+" diperbarui", false)

	case "update_instrument_settings":
		botID := strField(act, "botId")
		inst := strings.ToUpper(strField(act, "instrument"))
		if !pythonBotIDRe.MatchString(botID) || inst == "" {
			res.Error = "botId dan instrument wajib valid"
			return res
		}
		settings := act["settings"]
		if settings == nil {
			settings = act["config"]
		}
		if settings == nil {
			settings = act["patch"]
		}
		if settings == nil {
			res.Error = "settings wajib diisi"
			return res
		}
		return forward(http.MethodPut, pythonBotsBase+"/"+botID+"/instrument-settings/"+inst, settings, fmt.Sprintf("Setelan %s untuk bot %s diperbarui", inst, botID), false)

	case "start_bot":
		botID := strField(act, "botId")
		if !pythonBotIDRe.MatchString(botID) {
			res.Error = "botId tidak valid"
			return res
		}
		return forward(http.MethodPost, pythonBotsBase+"/"+botID+"/start", map[string]any{"confirmLive": true, "reason": "Hermes"}, "Bot "+botID+" dinyalakan", false)

	case "stop_bot":
		botID := strField(act, "botId")
		if !pythonBotIDRe.MatchString(botID) {
			res.Error = "botId tidak valid"
			return res
		}
		return forward(http.MethodPost, pythonBotsBase+"/"+botID+"/stop", map[string]any{"closeOpenPositions": boolField(act, "closeOpenPositions", false), "reason": "Hermes"}, "Bot "+botID+" dihentikan", false)

	case "pause_bot":
		botID := strField(act, "botId")
		if !pythonBotIDRe.MatchString(botID) {
			res.Error = "botId tidak valid"
			return res
		}
		return forward(http.MethodPost, pythonBotsBase+"/"+botID+"/pause", map[string]any{"reason": "Hermes"}, "Bot "+botID+" dijeda", false)

	case "resume_bot":
		botID := strField(act, "botId")
		if !pythonBotIDRe.MatchString(botID) {
			res.Error = "botId tidak valid"
			return res
		}
		return forward(http.MethodPost, pythonBotsBase+"/"+botID+"/resume", map[string]any{"reason": "Hermes"}, "Bot "+botID+" dilanjutkan", false)

	case "pause_all_bots":
		return forward(http.MethodPost, pythonBotsBase+"/pause-all", map[string]any{"reason": "Hermes"}, "Semua bot dijeda", false)

	case "resume_all_bots":
		return forward(http.MethodPost, pythonBotsBase+"/resume-all", map[string]any{"reason": "Hermes"}, "Semua bot dilanjutkan", false)

	case "import_custom_bot":
		def := act["definition"]
		if def == nil {
			res.Error = "definition JSON bot wajib diisi"
			return res
		}
		return forward(http.MethodPost, pythonBotsBase+"/custom", def, "Bot impor JSON disimpan", false)

	case "delete_custom_bot":
		botID := strField(act, "botId")
		if !pythonBotIDRe.MatchString(botID) {
			res.Error = "botId tidak valid"
			return res
		}
		return forward(http.MethodDelete, pythonBotsBase+"/custom/"+botID, nil, "Bot impor "+botID+" dihapus", false)

	case "run_backtest":
		botID := strField(act, "botId")
		if !pythonBotIDRe.MatchString(botID) {
			res.Error = "botId tidak valid"
			return res
		}
		payload := map[string]any{}
		if inst := strField(act, "instrument"); inst != "" {
			payload["instrument"] = strings.ToUpper(inst)
		}
		if patch := act["patch"]; patch != nil {
			payload["patch"] = patch
		}
		if rc, ok := act["replaceConfig"].(bool); ok {
			payload["replaceConfig"] = rc
		}
		if mh, ok := act["maxHoldMinutes"].(float64); ok && mh > 0 {
			payload["maxHoldMinutes"] = int(mh)
		}
		return forward(http.MethodPost, pythonBotsBase+"/"+botID+"/backtest", payload, "Backtest "+botID+" selesai", true)

	case "start_replay":
		botID := strField(act, "botId")
		if !pythonBotIDRe.MatchString(botID) {
			res.Error = "botId tidak valid"
			return res
		}
		inst := strField(act, "instrument")
		if inst == "" {
			inst = "XAUUSD"
		}
		days := 7
		if d, ok := act["days"].(float64); ok && (int(d) == 7 || int(d) == 14 || int(d) == 30) {
			days = int(d)
		}
		return forward(http.MethodPost, pythonBotsBase+"/"+botID+"/replay", map[string]any{"instrument": inst, "days": days}, fmt.Sprintf("Uji data lampau %s (%s, %d hari) dimulai", botID, inst, days), false)

	case "get_replay":
		botID := strField(act, "botId")
		if !pythonBotIDRe.MatchString(botID) {
			res.Error = "botId tidak valid"
			return res
		}
		return forward(http.MethodGet, pythonBotsBase+"/"+botID+"/replay", nil, "Hasil uji data lampau "+botID+" diambil", true)

	case "cancel_replay":
		botID := strField(act, "botId")
		if !pythonBotIDRe.MatchString(botID) {
			res.Error = "botId tidak valid"
			return res
		}
		return forward(http.MethodDelete, pythonBotsBase+"/"+botID+"/replay", nil, "Uji data lampau "+botID+" dibatalkan", false)

	case "update_risk_limits":
		return forward(http.MethodPut, "/v1/trading/risk-limits", act["limits"], "Batas risiko akun diperbarui", false)

	case "kill_switch":
		reason := strField(act, "reason")
		if reason == "" {
			reason = "Hermes kill switch"
		}
		return forward(http.MethodPost, "/v1/trading/kill-switch", map[string]any{"reason": reason}, "Kill switch diaktifkan", false)

	case "reset_kill_switch":
		return forward(http.MethodPost, "/v1/trading/kill-switch/reset", map[string]any{"reason": "Hermes reset"}, "Kill switch direset", false)

	case "open_position":
		return forward(http.MethodPost, "/v1/trading/positions", act["payload"], "Permintaan buka posisi dikirim", false)

	case "close_position":
		posID := strField(act, "positionId")
		if posID == "" {
			res.Error = "positionId wajib diisi"
			return res
		}
		return forward(http.MethodDelete, "/v1/trading/positions/"+posID, nil, "Posisi "+posID+" ditutup", false)

	case "place_order":
		return forward(http.MethodPost, "/v1/trading/orders", act["payload"], "Pending order dikirim", false)

	case "modify_order":
		ordID := strField(act, "orderId")
		if ordID == "" {
			res.Error = "orderId wajib diisi"
			return res
		}
		return forward(http.MethodPatch, "/v1/trading/orders/"+ordID, act["payload"], "Order "+ordID+" diubah", false)

	case "cancel_order":
		ordID := strField(act, "orderId")
		if ordID == "" {
			res.Error = "orderId wajib diisi"
			return res
		}
		return forward(http.MethodDelete, "/v1/trading/orders/"+ordID, nil, "Order "+ordID+" dibatalkan", false)

	case "start_autopilot":
		return forward(http.MethodPost, "/v1/trading/autopilot/start", map[string]any{}, "AI Autopilot dinyalakan", false)

	case "stop_autopilot":
		return forward(http.MethodPost, "/v1/trading/autopilot/stop", map[string]any{}, "AI Autopilot dihentikan", false)

	case "update_autopilot":
		return forward(http.MethodPut, "/v1/trading/autopilot/config", act["config"], "Setelan AI Autopilot diperbarui", false)

	case "create_alarm":
		return forward(http.MethodPost, "/v1/trading/alarms", act["payload"], "Alarm harga dibuat", false)

	case "delete_alarm":
		alarmID := strField(act, "alarmId")
		if alarmID == "" {
			res.Error = "alarmId wajib diisi"
			return res
		}
		return forward(http.MethodDelete, "/v1/trading/alarms/"+alarmID, nil, "Alarm "+alarmID+" dihapus", false)

	case "update_margin_alert":
		return forward(http.MethodPut, "/v1/trading/alarms/margin", act["payload"], "Peringatan margin diperbarui", false)

	case "update_notifications":
		if acctID == "" {
			res.Error = "accountId wajib diisi untuk notifikasi WhatsApp"
			return res
		}
		cur, _ := tradingx.LoadAccountNotificationSettings(ctx, f.St.DB, acctID)
		if en, ok := act["enabled"].(bool); ok {
			cur.Enabled = en
		}
		if rawNums, ok := act["numbers"].([]any); ok {
			nums := make([]string, 0, len(rawNums))
			for _, item := range rawNums {
				if s, ok := item.(string); ok {
					nums = append(nums, s)
				}
			}
			cur.Numbers = nums
		}
		if rawCats, ok := act["categories"].([]any); ok {
			cats := make([]string, 0, len(rawCats))
			for _, item := range rawCats {
				if s, ok := item.(string); ok {
					cats = append(cats, s)
				}
			}
			cur.Categories = cats
		}
		saved, err := tradingx.SaveAccountNotificationSettings(ctx, f.St.DB, acctID, cur)
		if err != nil {
			res.Error = err.Error()
			return res
		}
		res.OK = true
		res.Summary = fmt.Sprintf("Notifikasi WhatsApp akun disimpan (%d nomor, aktif=%t)", len(saved.EffectiveNumbers()), saved.Enabled)
		f.record(ctx, "hermes.action.update_notifications", "success", map[string]string{"accountId": acctID})
		return res

	case "test_notifications":
		if !f.waReady(ctx) {
			res.Error = "OpenWA belum terhubung"
			return res
		}
		cfg, err := tradingx.LoadAccountNotificationSettings(ctx, f.St.DB, acctID)
		if err != nil || len(cfg.EffectiveNumbers()) == 0 {
			res.Error = "Nomor WhatsApp untuk akun ini belum diatur"
			return res
		}
		msg := appendPublicChartLink("*Pesan uji dari Hermes (Nyxholm Desk)*\nKoneksi notifikasi WhatsApp aktif.\n"+tradingx.FormatTSWib(time.Now()), f.GuestChartURL())
		sent := 0
		for _, num := range cfg.EffectiveNumbers() {
			if f.sendWhatsApp(ctx, num, msg) == "" {
				sent++
			}
		}
		if sent == 0 {
			res.Error = "Gagal mengirim pesan uji WhatsApp"
			return res
		}
		res.OK = true
		res.Summary = fmt.Sprintf("Pesan uji terkirim ke %d nomor", sent)
		return res

	case "set_instrument":
		inst := strField(act, "instrument")
		if inst == "" {
			res.Error = "instrument wajib diisi"
			return res
		}
		return forward(http.MethodPut, "/v1/trading/instrument", map[string]any{"instrument": inst}, "Instrumen aktif diganti ke "+inst, false)

	case "get_journal":
		return forward(http.MethodGet, "/v1/trading/journal", nil, "Ringkasan jurnal diambil", true)

	case "list_users":
		rows, err := f.St.ListUsers(ctx)
		if err != nil {
			res.Error = "Gagal memuat daftar pengguna: " + err.Error()
			return res
		}
		type userItem struct {
			ID     string   `json:"id"`
			Name   string   `json:"name"`
			Email  string   `json:"email"`
			Active bool     `json:"active"`
			Bots   []string `json:"bots"`
		}
		items := make([]userItem, 0, len(rows))
		for _, row := range rows {
			if row.User.Role == "admin" {
				continue
			}
			bots, _ := f.St.ListUserBots(ctx, row.User.ID)
			items = append(items, userItem{
				ID:     row.User.ID,
				Name:   row.User.Name,
				Email:  row.User.Email,
				Active: !row.User.DisabledAt.Valid,
				Bots:   bots,
			})
		}
		res.OK = true
		res.Summary = fmt.Sprintf("Daftar %d pengguna non-admin diambil", len(items))
		res.Data = mustJSON(items)
		return res

	case "sync_bot_config_to_user":
		targetID := strField(act, "targetUserId")
		if targetID == "" {
			query := strings.ToLower(strField(act, "targetName"))
			if query == "" {
				query = strings.ToLower(strField(act, "targetEmail"))
			}
			if query == "" {
				res.Error = "targetUserId atau targetName wajib diisi"
				return res
			}
			rows, err := f.St.ListUsers(ctx)
			if err != nil {
				res.Error = "Gagal mencari pengguna: " + err.Error()
				return res
			}
			var matchedID string
			matches := 0
			for _, row := range rows {
				if row.User.Role == "admin" {
					continue
				}
				if strings.Contains(strings.ToLower(row.User.Name), query) || strings.Contains(strings.ToLower(row.User.Email), query) {
					matchedID = row.User.ID
					matches++
				}
			}
			if matches == 0 {
				res.Error = "Pengguna tidak ditemukan untuk pencarian: " + query
				return res
			}
			if matches > 1 {
				res.Error = "Lebih dari satu pengguna cocok untuk pencarian: " + query + ". Sebutkan targetUserId atau email lebih spesifik."
				return res
			}
			targetID = matchedID
		}
		syncRes, status, _, msg := f.syncBotConfigToUser(ctx, targetID, strField(act, "botId"), strField(act, "accountId"))
		if status != http.StatusOK {
			res.Error = msg
			return res
		}
		res.OK = syncRes.OK
		res.Data = mustJSON(syncRes)
		if syncRes.OK {
			res.Summary = fmt.Sprintf("Setelan bot (%s) diperbarui ke akun %s (%d sinkronisasi, risiko pengguna tidak diubah)", strings.Join(syncRes.Bots, ", "), syncRes.TargetUserName, syncRes.SyncedCount)
		} else {
			res.Error = fmt.Sprintf("Sebagian/seluruh sinkronisasi gagal (%d berhasil, %d gagal)", syncRes.SyncedCount, syncRes.FailedCount)
		}
		return res

	default:
		res.Error = "Aksi tidak dikenali: " + name
		return res
	}
}

func (f *Features) handleHermesChatStream(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	var req hermesChatRequest
	if err := json.NewDecoder(io.LimitReader(r.Body, 12<<20)).Decode(&req); err != nil {
		problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Payload JSON tidak valid")
		return
	}
	images := sanitizeHermesImages(req.Images)
	msg := strings.TrimSpace(req.Message)
	if msg == "" && len(images) == 0 {
		problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Pesan atau gambar wajib diisi")
		return
	}
	if msg == "" {
		msg = "Analisa gambar terlampir."
	}
	if len(msg) > hermesMaxMessageChars {
		msg = msg[:hermesMaxMessageChars]
	}

	cfg, err := tradingx.LoadAIConfig(ctx, f.St.DB)
	if err != nil {
		problem.Write(w, r, http.StatusInternalServerError, problem.CodeInternal, "Gagal memuat konfigurasi AI")
		return
	}
	prof, ok := f.resolveTradingHermesProfile(ctx, cfg.HermesProfileID)
	if !ok {
		problem.Write(w, r, http.StatusConflict, "hermes_not_configured", "Profil Hermes belum dihubungkan. Buka halaman Koneksi untuk mengaturnya.")
		return
	}

	focusAcct := f.resolveHermesTargetAccount(ctx, strings.TrimSpace(req.AccountID), "")
	snapshot := f.buildHermesAppSnapshot(ctx, focusAcct)
	sysPrompt := hermesMasterSystemPrompt(snapshot)

	rawMsgs := make([]json.RawMessage, 0, hermesMaxHistoryTurns+1+hermesMaxRounds*2)
	start := 0
	if len(req.History) > hermesMaxHistoryTurns {
		start = len(req.History) - hermesMaxHistoryTurns
	}
	for _, h := range req.History[start:] {
		if h.Role != "user" && h.Role != "assistant" {
			continue
		}
		if strings.TrimSpace(h.Content) == "" {
			continue
		}
		b, _ := json.Marshal(map[string]string{"role": h.Role, "content": h.Content})
		rawMsgs = append(rawMsgs, b)
	}
	rawMsgs = append(rawMsgs, buildHermesUserMessage(msg, images))

	w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Connection", "keep-alive")
	w.Header().Set("X-Accel-Buffering", "no")
	w.WriteHeader(http.StatusOK)

	rc := http.NewResponseController(w)
	_ = rc.SetWriteDeadline(time.Time{})
	_ = rc.Flush()
	sendEvent := func(payload any) {
		if ctx.Err() != nil {
			return
		}
		b, _ := json.Marshal(payload)
		_, _ = fmt.Fprintf(w, "data: %s\n\n", b)
		_ = rc.Flush()
	}

	allResults := make([]hermesActionResult, 0)
	for round := 0; round < hermesMaxRounds; round++ {
		if ctx.Err() != nil {
			return
		}
		var full strings.Builder
		streamErr := f.Hermes.StreamTextDeltas(ctx, prof.ID, hermesx.ChatStreamRequest{
			SessionKey: "nyxholm-hermes-master",
			System:     sysPrompt,
			Messages:   rawMsgs,
		}, func(delta string) {
			if ctx.Err() != nil {
				return
			}
			full.WriteString(delta)
			sendEvent(map[string]string{"delta": delta})
		})
		if ctx.Err() != nil {
			return
		}
		if streamErr != nil {
			sendEvent(map[string]string{"error": tradingx.SanitizeFreeText(streamErr.Error())})
			_, _ = fmt.Fprint(w, "data: [DONE]\n\n")
			_ = rc.Flush()
			return
		}

		actions := extractHermesActions(full.String())
		if len(actions) == 0 {
			break
		}

		roundResults := make([]hermesActionResult, 0, len(actions))
		needFollowUp := false
		for _, a := range actions {
			if ctx.Err() != nil {
				return
			}
			r := f.executeHermesAction(ctx, a, focusAcct)
			roundResults = append(roundResults, r)
			allResults = append(allResults, r)
			if isInspectionAction(r.Action) || !r.OK {
				needFollowUp = true
			}
		}
		sendEvent(map[string]any{"actions": allResults})

		if !needFollowUp || round == hermesMaxRounds-1 {
			var sb strings.Builder
			sb.WriteString("\n\n### Hasil Eksekusi\n")
			sb.WriteString("| Aksi | Status | Keterangan |\n|---|---|---|\n")
			for _, res := range roundResults {
				status := "Berhasil"
				note := res.Summary
				if !res.OK {
					status = "Gagal"
					note = res.Error
				}
				sb.WriteString(fmt.Sprintf("| `%s` | **%s** | %s |\n", res.Action, status, strings.ReplaceAll(note, "|", "/")))
			}
			sendEvent(map[string]string{"delta": sb.String()})
			break
		}

		// Feed inspection/backtest results back to Hermes so it can iterate autonomously.
		ab, _ := json.Marshal(map[string]string{"role": "assistant", "content": full.String()})
		rb, _ := json.Marshal(roundResults)
		fb, _ := json.Marshal(map[string]string{
			"role":    "user",
			"content": "Hasil eksekusi aksi di atas (lanjutkan analisa, iterasi backtest, atau terapkan konfigurasi terbaik dalam format Markdown):\n" + string(rb),
		})
		rawMsgs = append(rawMsgs, ab, fb)
		sendEvent(map[string]string{"delta": "\n\n"})
	}

	_, _ = fmt.Fprint(w, "data: [DONE]\n\n")
	_ = rc.Flush()
}
