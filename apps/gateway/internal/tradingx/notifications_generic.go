package tradingx

import (
	"encoding/json"
	"fmt"
	"strconv"
	"strings"
	"time"
)

// FlexString decodes a JSON string, number or bool into its text form.
type FlexString string

// UnmarshalJSON implements json.Unmarshaler.
func (f *FlexString) UnmarshalJSON(b []byte) error {
	s := strings.TrimSpace(string(b))
	if s == "null" {
		*f = ""
		return nil
	}
	if strings.HasPrefix(s, `"`) {
		var v string
		if err := json.Unmarshal(b, &v); err != nil {
			return err
		}
		*f = FlexString(strings.TrimSpace(v))
		return nil
	}
	*f = FlexString(s)
	return nil
}

func (f FlexString) String() string { return string(f) }

// wibTimeText turns an RFC3339 timestamp into "HH:mm:ss WIB" (same day) or full WIB text; other text passes through.
func wibTimeText(raw string) string {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return ""
	}
	if t, err := time.Parse(time.RFC3339Nano, raw); err == nil {
		return FormatTSWib(t)
	}
	if n, err := strconv.ParseInt(raw, 10, 64); err == nil && n > 1_000_000_000 {
		if n > 1_000_000_000_000 {
			return FormatTSWib(time.UnixMilli(n))
		}
		return FormatTSWib(time.Unix(n, 0))
	}
	return raw
}

func isGenericNotificationEvent(event string) bool {
	switch strings.ToLower(strings.TrimSpace(event)) {
	case "position_opened", "position_closed", "sltp_modified", "autopilot_schedule":
		return false
	}
	_, ok := EventCategory(event)
	return ok
}

func genericTitle(event string) string {
	e := strings.ToLower(strings.TrimSpace(event))
	switch e {
	case "position_partial", "position_partially_closed":
		return "🎯 *CLOSE SEBAGIAN*"
	case "ratchet":
		return "🔒 *RATCHET SL DIGESER*"
	case "feed_stale":
		return "⚠️ *FEED HARGA TERLAMBAT*"
	case "order_rejected":
		return "🚫 *ORDER DITOLAK BROKER*"
	case "requote":
		return "🔁 *REQUOTE*"
	case "llm_timeout":
		return "⏱️ *AI TIMEOUT*"
	case "router_fallback":
		return "🔀 *ROUTER AI BERALIH KE CADANGAN*"
	case "bucket_low":
		return "🪫 *KUOTA AI MENIPIS*"
	case "llm_all_failed":
		return "🛑 *SEMUA MODEL AI GAGAL*"
	case "daily_journal":
		return "📒 *JURNAL HARIAN*"
	case "bot_error":
		return "🛑 *ERROR BOT*"
	case "cooldown_bot_streak":
		return "⏸️ *COOLDOWN BOT*"
	case "cooldown_bot_day_halted":
		return "⛔ *BOT BERHENTI HARI INI*"
	case "audit_bot_ownership":
		return "🚫 *AKSI BOT DITOLAK (BUKAN PEMILIK POSISI)*"
	}
	switch {
	case strings.HasPrefix(e, "cooldown"):
		return "⏸️ *COOLDOWN AKTIF*"
	case strings.HasPrefix(e, "reevaluation"):
		return "🔎 *EVALUASI ULANG*"
	case strings.HasPrefix(e, "audit"):
		return "🧾 *AUDIT LOSS*"
	case strings.HasPrefix(e, "ratchet"):
		return "🔒 *RATCHET SL DIGESER*"
	}
	return "🔔 *NOTIFIKASI TRADING*"
}

// formatGenericNotification renders engine events that have no dedicated template.
func formatGenericNotification(ev TradeNotificationEvent, fx IDRConverter) string {
	title := genericTitle(ev.Event)
	if strings.EqualFold(strings.TrimSpace(ev.Event), "bucket_low") && (ev.MinLot != "" || ev.RiskAmount != "") {
		title = "🪫 *BUCKET RISIKO DI BAWAH LOT MINIMUM*"
	}
	if hasEventActor(ev) {
		title = strings.Replace(title, "*", "*"+EventOwnerLabel(ev)+": ", 1)
	}
	lines := []string{title}
	if strings.TrimSpace(ev.Instrument) != "" {
		lines = append(lines, fmt.Sprintf("• Instrumen: *%s*", FormatInstrumentLabel(ev.Instrument)))
	}
	if lot := lotText(ev.Volume); lot != "" {
		lines = append(lines, fmt.Sprintf("• Lot: *%s*", lot))
	}
	if txt, _ := formatSignedMoney(ev.NetPnL, ev.Currency); txt != "" {
		lines = append(lines, fmt.Sprintf("• PnL: *%s*", moneyWithIDR(fx, ev.NetPnL, ev.Currency, txt, true)))
	}
	if txt := formatBalanceMoney(ev.Balance, ev.Currency); txt != "" {
		lines = append(lines, fmt.Sprintf("• Saldo: %s", moneyWithIDR(fx, ev.Balance, ev.Currency, txt, false)))
	}
	if ev.OpenPositions > 0 {
		lines = append(lines, fmt.Sprintf("• Posisi terbuka: %d", ev.OpenPositions))
	}
	if strings.EqualFold(strings.TrimSpace(ev.Event), "requote") {
		if ev.EntryPrice != "" {
			lines = append(lines, fmt.Sprintf("• Harga diminta: %s", ev.EntryPrice))
		}
		if ev.CurrentPrice != "" {
			lines = append(lines, fmt.Sprintf("• Harga baru broker: *%s*", ev.CurrentPrice))
		}
	}
	if ev.AgeSeconds != "" {
		lines = append(lines, fmt.Sprintf("• Umur harga terakhir: *%s detik*", ev.AgeSeconds))
	}
	if ev.RiskAtMinLot != "" {
		txt := formatBalanceMoney(ev.RiskAtMinLot.String(), ev.Currency)
		lines = append(lines, fmt.Sprintf("• Risiko lot minimum: %s", moneyWithIDR(fx, ev.RiskAtMinLot.String(), ev.Currency, txt, false)))
	}
	if ev.MaxRiskAmount != "" {
		// The skip rule compares the minimum-lot risk with this cap, not with the bucket target.
		txt := formatBalanceMoney(ev.MaxRiskAmount.String(), ev.Currency)
		lines = append(lines, fmt.Sprintf("• Batas risiko per trade (aturan tolak): %s", moneyWithIDR(fx, ev.MaxRiskAmount.String(), ev.Currency, txt, false)))
	}
	if ev.RiskAmount != "" {
		label := "Risiko bucket"
		if ev.MaxRiskAmount != "" {
			label = "Target sizing bucket"
		}
		txt := formatBalanceMoney(ev.RiskAmount.String(), ev.Currency)
		lines = append(lines, fmt.Sprintf("• %s: %s", label, moneyWithIDR(fx, ev.RiskAmount.String(), ev.Currency, txt, false)))
	}
	if ev.MinLot != "" {
		lines = append(lines, fmt.Sprintf("• Lot minimum broker: *%s*", ev.MinLot))
	}
	if ev.Model != "" {
		lines = append(lines, fmt.Sprintf("• Model: %s", ev.Model))
	}
	if ev.TimeoutSeconds != "" {
		if ev.RouterTimeoutSeconds != "" {
			lines = append(lines, fmt.Sprintf("• Batas waktu: %s detik (router %s detik per model)", ev.TimeoutSeconds, ev.RouterTimeoutSeconds))
		} else {
			lines = append(lines, fmt.Sprintf("• Batas waktu: %s detik", ev.TimeoutSeconds))
		}
	}
	if ev.BrokerCode != "" {
		lines = append(lines, fmt.Sprintf("• Kode broker: %s", ev.BrokerCode))
	}
	if ev.Result != "" {
		lines = append(lines, fmt.Sprintf("• Hasil: *%s*", ev.Result))
	}
	if r := noteText(ev); r != "" {
		label := "Keterangan"
		if strings.EqualFold(strings.TrimSpace(ev.Event), "order_rejected") {
			label = "Alasan broker"
		}
		lines = append(lines, fmt.Sprintf("• %s: %s", label, r))
	}
	if ev.RecheckAt != "" {
		lines = append(lines, fmt.Sprintf("• Cek ulang: *%s*", wibTimeText(ev.RecheckAt.String())))
	}
	if ev.PositionID != "" {
		lines = append(lines, fmt.Sprintf("• ID: `%s`", ev.PositionID))
	}
	return strings.Join(lines, "\n")
}

// SampleNotificationEvent returns a deterministic sample event for the preview of a category.
func SampleNotificationEvent(category string) (TradeNotificationEvent, bool) {
	switch category {
	case CategoryExecution:
		return TradeNotificationEvent{Event: "position_closed", Mode: "real", Instrument: "XAUUSD", Side: "sell", Direction: "buy", Volume: "0.05", EntryPrice: "2640.08", ExitPrice: "2652.28", NetPnL: "12.40", Currency: "USD", Balance: "1012.40", ExitReason: "TP_HIT", BotID: "mm_hunter", PositionID: "contoh-001"}, true
	case CategoryRatchet:
		return TradeNotificationEvent{Event: "sltp_modified", Mode: "real", Instrument: "XAUUSD", Side: "buy", Volume: "0.05", EntryPrice: "2640.08", CurrentPrice: "2646.50", OldStopLoss: "2636.78", StopLoss: "2640.32", TakeProfit: "2652.28", FloatingPnL: "9.80", LockedPnL: "0.60", Currency: "USD", ChangeKind: "break_even", BotID: "mm_hunter", Source: "autopilot", PositionID: "contoh-001"}, true
	case CategoryAuditCooldown:
		return TradeNotificationEvent{Event: "cooldown_started", Instrument: "XAUUSD", NetPnL: "-8.20", Currency: "USD", Reason: "3 loss beruntun. Entry baru ditahan 30 menit."}, true
	case CategorySystemHealth:
		return TradeNotificationEvent{Event: "feed_stale", Instrument: "XAUUSD", Reason: "Harga terakhir diterima 45 detik lalu."}, true
	case CategoryDailyReport:
		return TradeNotificationEvent{Event: "daily_journal", NetPnL: "34.60", Currency: "USD", Balance: "1034.60", OpenPositions: 1, Reason: "5 trade, 3 profit, 2 loss."}, true
	}
	return TradeNotificationEvent{}, false
}
