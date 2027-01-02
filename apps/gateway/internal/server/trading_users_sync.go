package server

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

var syncableBuiltinBots = []string{"mm_hunter", "trend_runner"}

// riskOverrideKeys lists flat RiskConfig keys (and aliases) stripped from
// instrumentOverrides and accountProfileOverrides so syncing bot settings
// never overwrites another user's own risk/lot rules.
var riskOverrideKeys = map[string]bool{
	"capitalUsd":                       true,
	"enableRiskCap":                    true,
	"enableLossStreakCooldown":         true,
	"enableTradesPerHour":              true,
	"enablePositionLimit":              true,
	"maxOpenPositions":                 true,
	"maxPositionsPerInstrument":        true,
	"riskPerTradeUsd":                  true,
	"maxDailyLossUsd":                  true,
	"maxDailyProfitUsd":                true,
	"maxConsecutiveLosses":             true,
	"cooldownSecondsAfterStreak":       true,
	"cooldownMinutesAfterLoss":         true,
	"maxTradesPerHour":                 true,
	"maxTradesPerDay":                  true,
	"maxDailyTrades":                   true,
	"requireSL":                        true,
	"maxLot":                           true,
	"maxLotSize":                       true,
	"minLotSize":                       true,
	"fixedLot":                         true,
	"fixedLotSize":                     true,
	"adaptiveLot":                      true,
	"enableDailyLossHalt":              true,
	"dailyHaltAppliesToExecutionModes": true,
	"positionLimitScope":               true,
	"maxRiskPctOfEquity":               true,
	"maxRiskPercent":                   true,
	"riskPercent":                      true,
	"countExternalPositions":           true,
	"maxConcurrentPositions":           true,
	"lotSizingMode":                    true,
	"lotMode":                          true,
	"dailyLossLimitUsd":                true,
	"dailyProfitTargetUsd":             true,
	"maxSpreadRiskRatio":               true,
}

type botConfigSyncRequest struct {
	BotID           string `json:"botId"`
	SourceAccountID string `json:"sourceAccountId"`
}

type botConfigSyncItemResult struct {
	BotID     string `json:"botId"`
	AccountID string `json:"accountId,omitempty"`
	OK        bool   `json:"ok"`
	Error     string `json:"error,omitempty"`
}

type botConfigSyncResult struct {
	OK             bool                      `json:"ok"`
	TargetUserID   string                    `json:"targetUserId"`
	TargetUserName string                    `json:"targetUserName"`
	Bots           []string                  `json:"bots"`
	SyncedCount    int                       `json:"syncedCount"`
	FailedCount    int                       `json:"failedCount"`
	Results        []botConfigSyncItemResult `json:"results"`
}

func isRiskOverrideKey(k string) bool {
	return strings.HasPrefix(k, "risk.") || riskOverrideKeys[k]
}

func deepCopyValue(v any) any {
	switch x := v.(type) {
	case map[string]any:
		out := make(map[string]any, len(x))
		for k, val := range x {
			out[k] = deepCopyValue(val)
		}
		return out
	case []any:
		out := make([]any, len(x))
		for i, val := range x {
			out[i] = deepCopyValue(val)
		}
		return out
	default:
		return x
	}
}

func stripRiskFromOverrides(overrides any) map[string]any {
	src, ok := overrides.(map[string]any)
	if !ok || len(src) == 0 {
		return map[string]any{}
	}
	out := make(map[string]any, len(src))
	for scope, rawBlock := range src {
		block, ok := rawBlock.(map[string]any)
		if !ok {
			continue
		}
		cleaned := make(map[string]any, len(block))
		for k, v := range block {
			if isRiskOverrideKey(k) {
				continue
			}
			cleaned[k] = deepCopyValue(v)
		}
		out[scope] = cleaned
	}
	return out
}

// sanitizeBotConfigForSync copies an admin bot's activeConfig and removes
// lifecycle flags, account binding, and all risk/lot rules so the target user
// keeps their own running state and risk limits.
func sanitizeBotConfigForSync(raw map[string]any) map[string]any {
	out := make(map[string]any, len(raw))
	for k, v := range raw {
		switch k {
		case "botId", "enabled", "executionMode", "accountKey", "risk":
			continue
		case "instrumentOverrides", "accountProfileOverrides":
			out[k] = stripRiskFromOverrides(v)
		default:
			out[k] = deepCopyValue(v)
		}
	}
	return out
}

func (f *Features) syncBotConfigToUser(ctx context.Context, targetUserID, requestedBotID, sourceAccountID string) (botConfigSyncResult, int, string, string) {
	var res botConfigSyncResult
	if f.Trading == nil {
		return res, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine belum dikonfigurasi."
	}
	targetUserID = strings.TrimSpace(targetUserID)
	if targetUserID == "" {
		return res, http.StatusBadRequest, problem.CodeBadRequest, "ID pengguna wajib diisi."
	}
	u, err := f.St.GetUser(ctx, targetUserID)
	if err != nil {
		if errors.Is(err, sql.ErrNoRows) {
			return res, http.StatusNotFound, problem.CodeNotFound, "Pengguna tidak ditemukan."
		}
		return res, http.StatusInternalServerError, problem.CodeInternal, "Gagal memuat data pengguna."
	}
	if u.Role == "admin" {
		return res, http.StatusBadRequest, "cannot_sync_admin", "Tidak dapat menyalin setelan ke sesama akun admin."
	}
	hasEng, err := f.Auth.HasEngine(ctx, &u)
	if err != nil {
		return res, http.StatusInternalServerError, problem.CodeInternal, "Gagal memeriksa engine pengguna."
	}
	if !hasEng {
		return res, http.StatusConflict, "user_has_no_engine", "Pengguna ini belum menyambungkan akun Exness."
	}
	granted, err := f.St.ListUserBots(ctx, targetUserID)
	if err != nil {
		return res, http.StatusInternalServerError, problem.CodeInternal, "Gagal memuat izin bot pengguna."
	}

	reqBot := strings.ToLower(strings.TrimSpace(requestedBotID))
	var botsToSync []string
	if reqBot == "" || reqBot == "all" {
		for _, b := range syncableBuiltinBots {
			if slices.Contains(granted, b) {
				botsToSync = append(botsToSync, b)
			}
		}
		if len(botsToSync) == 0 {
			return res, http.StatusForbidden, "bot_not_granted", "Pengguna ini belum diberi izin untuk bot bawaan (MM Hunter atau Trend Runner)."
		}
	} else {
		if !slices.Contains(syncableBuiltinBots, reqBot) {
			return res, http.StatusBadRequest, "invalid_bot", "Hanya bot bawaan (mm_hunter atau trend_runner) yang dapat disalin."
		}
		if !slices.Contains(granted, reqBot) {
			return res, http.StatusForbidden, "bot_not_granted", "Pengguna ini belum diberi izin untuk bot tersebut."
		}
		botsToSync = []string{reqBot}
	}

	var acctIDs []string
	if f.Engines != nil {
		acctIDs, _ = f.Engines.AccountIDs(ctx, targetUserID)
	}
	if len(acctIDs) == 0 {
		acctIDs = []string{""}
	}

	res.TargetUserID = u.ID
	res.TargetUserName = u.Name
	res.Bots = botsToSync
	res.Results = make([]botConfigSyncItemResult, 0, len(botsToSync)*len(acctIDs))

	srcCtxBase := f.accountCtx(ctx, sourceAccountID)
	for _, botID := range botsToSync {
		srcCtx, srcCancel := context.WithTimeout(srcCtxBase, 15*time.Second)
		var srcDetail struct {
			ActiveConfig map[string]any `json:"activeConfig"`
		}
		st, gerr := f.Trading.ForwardJSON(srcCtx, http.MethodGet, pythonBotsBase+"/"+botID+"?includeSchema=false&fields=activeConfig", nil, "", &srcDetail)
		srcCancel()
		if gerr != nil || st < 200 || st >= 300 || len(srcDetail.ActiveConfig) == 0 {
			msg := "Gagal membaca setelan bot " + botID + " dari akun admin."
			if gerr != nil {
				msg = gerr.Error()
			}
			if len(botsToSync) == 1 {
				return res, http.StatusBadGateway, "source_config_unavailable", msg
			}
			for _, acctID := range acctIDs {
				res.FailedCount++
				res.Results = append(res.Results, botConfigSyncItemResult{BotID: botID, AccountID: acctID, OK: false, Error: msg})
			}
			continue
		}

		patch := sanitizeBotConfigForSync(srcDetail.ActiveConfig)
		body := map[string]any{
			"config":      patch,
			"updatedBy":   "admin_sync",
			"reason":      "Update setelan bot dari admin (tanpa risk)",
			"replace":     false,
			"confirmLive": true,
		}

		for _, acctID := range acctIDs {
			dstCtx := owner.With(ctx, targetUserID)
			if acctID != "" {
				dstCtx = owner.WithAccount(dstCtx, acctID)
			}
			dstCtx, dstCancel := context.WithTimeout(dstCtx, 15*time.Second)
			var putResp json.RawMessage
			pst, perr := f.Trading.ForwardJSON(dstCtx, http.MethodPut, pythonBotsBase+"/"+botID+"/config", body, "", &putResp)
			dstCancel()
			if perr != nil || pst < 200 || pst >= 300 {
				errMsg := "Gagal memperbarui setelan bot di engine pengguna."
				if perr != nil {
					errMsg = perr.Error()
				} else if len(putResp) > 0 {
					errMsg = string(putResp)
				}
				res.FailedCount++
				res.Results = append(res.Results, botConfigSyncItemResult{BotID: botID, AccountID: acctID, OK: false, Error: errMsg})
				continue
			}
			res.SyncedCount++
			res.Results = append(res.Results, botConfigSyncItemResult{BotID: botID, AccountID: acctID, OK: true})
		}
	}

	res.OK = res.SyncedCount > 0 && res.FailedCount == 0
	f.record(ctx, audit.ActionUserBotConfigSynced, audit.Success, map[string]string{
		"targetUser": u.Email,
		"bots":       strings.Join(botsToSync, ","),
		"synced":     strconv.Itoa(res.SyncedCount),
		"failed":     strconv.Itoa(res.FailedCount),
	})
	return res, http.StatusOK, "", ""
}

// UserBotConfigSyncHandler serves POST /v1/users/{id}/bot-config/sync.
// It copies the admin's built-in bot settings (excluding lifecycle state,
// accountKey, and all risk/lot rules) to the target user's Exness engine(s).
func (f *Features) UserBotConfigSyncHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx := httpctx.With(r.Context(), r, w)
		var req botConfigSyncRequest
		if r.Body != nil {
			dec := json.NewDecoder(io.LimitReader(r.Body, 1<<20))
			if err := dec.Decode(&req); err != nil && !errors.Is(err, io.EOF) {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Payload JSON tidak valid.")
				return
			}
		}
		res, status, code, msg := f.syncBotConfigToUser(ctx, r.PathValue("id"), req.BotID, req.SourceAccountID)
		if status != http.StatusOK {
			problem.Write(w, r, status, code, msg)
			return
		}
		writeJSON(w, http.StatusOK, res)
	})
}
