package tradingx

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/fxrate"
)

// IDRConverter converts an account-currency amount (USD, USC, EUR, ...) to IDR.
// *fxrate.Service satisfies it; cent currencies are divided by 100 inside Convert.
type IDRConverter interface {
	Convert(amount float64, currency string) (idr, rate float64, updatedAt time.Time, err error)
}

// WANotificationConfig persists WhatsApp (OpenWA) alert settings for Trading position open/close/SL-TP events.
type WANotificationConfig struct {
	Enabled     bool     `json:"enabled"`
	WASession   string   `json:"waSession"`
	Recipients  []string `json:"recipients"`
	NotifyOpen  bool     `json:"notifyOpen"`
	NotifyClose bool     `json:"notifyClose"`
	NotifySLTP  bool     `json:"notifySltp"`
	UpdatedAt   int64    `json:"updatedAt"`
}

// TradeNotificationEvent describes a position open/close, SL/TP modification, or scheduled Autopilot lifecycle event emitted by trading-engine.
type TradeNotificationEvent struct {
	// AccountID is the gateway Exness account id; empty means the active account.
	AccountID string `json:"accountId,omitempty"`
	// Severity: "info" | "warning" | "critical" (empty = important). INFO is dropped unless category is daily_report.
	Severity string `json:"severity,omitempty"`
	// Category optionally overrides the event-name mapping (one of AllWACategories).
	Category      string `json:"category,omitempty"`
	Event         string `json:"event"` // "position_opened" | "position_closed" | "sltp_modified" | "autopilot_schedule"
	Mode          string `json:"mode"`  // "demo_sim" | "real"
	Instrument    string `json:"instrument"`
	Side          string `json:"side"` // "buy" | "sell"
	Volume        string `json:"volume"`
	PositionID    string `json:"positionId,omitempty"`
	EntryPrice    string `json:"entryPrice,omitempty"`
	ExitPrice     string `json:"exitPrice,omitempty"`
	CurrentPrice  string `json:"currentPrice,omitempty"`
	OldStopLoss   string `json:"oldStopLoss,omitempty"`
	StopLoss      string `json:"stopLoss,omitempty"`
	OldTakeProfit string `json:"oldTakeProfit,omitempty"`
	TakeProfit    string `json:"takeProfit,omitempty"`
	NetPnL        string `json:"netPnl,omitempty"`
	Currency      string `json:"currency,omitempty"`
	FloatingPnL   string `json:"floatingPnl,omitempty"`
	LockedPnL     string `json:"lockedPnl,omitempty"`
	Commission    string `json:"commission,omitempty"`
	Balance       string `json:"balance,omitempty"`
	Source        string `json:"source,omitempty"`       // "manual" | "ai_agent" | "autopilot" | "pending" | "sl" | "tp" | "stop_out" | "kill_switch" | "broker"
	ChangeKind    string `json:"changeKind,omitempty"`   // "break_even" | "sl_plus" | "sl_tighten" | "tp_adjusted" | "tp_removed" | "sltp_updated" | "started" | "resumed" | "winding_down" | "stopped"
	CloseTrigger  string `json:"closeTrigger,omitempty"` // "tp" | "sl_plus" | "break_even" | "sl" | "stop_out" | "kill_switch" | "ai_close" | "manual_close" | "broker"
	// Direction is the OPENING side of the position ("buy" | "sell"). Exness reports the closing
	// deal of a SELL as BUY, so close titles use Direction before Side.
	Direction string `json:"direction,omitempty"`
	// ExitReason is the canonical close classification from trading-engine (app.ledger.pairing):
	// SL_HIT | SL_PLUS_HIT | BE_HIT | TP_PARTIAL | TP_HIT | AI_CLOSE | MANUAL_CLOSE | BOT_CLOSE | STOP_OUT | KILL_SWITCH | UNKNOWN.
	// It wins over CloseTrigger; CloseTrigger stays for older engines.
	ExitReason     string `json:"exitReason,omitempty"`
	ScheduleWindow string `json:"scheduleWindow,omitempty"`
	OpenPositions  int    `json:"openPositions,omitempty"`
	Reason         string `json:"reason,omitempty"`
	Timestamp      string `json:"timestamp,omitempty"`
	// Fields below feed the desk message formatters; numbers and strings are both accepted.
	RecheckAt      FlexString `json:"recheckAt,omitempty"`      // cooldown/audit: when the engine re-checks (RFC3339 or text)
	Result         FlexString `json:"result,omitempty"`         // reevaluation outcome
	AgeSeconds     FlexString `json:"ageSeconds,omitempty"`     // feed_stale: age of the last quote
	MinLot         FlexString `json:"minLot,omitempty"`         // bucket_low: broker minimum lot
	RiskAmount     FlexString `json:"riskAmount,omitempty"`     // bucket_low: sizing target of the bucket (account currency)
	MaxRiskAmount  FlexString `json:"maxRiskAmount,omitempty"`  // bucket_low: hard per-trade cap the skip compares against
	RiskAtMinLot   FlexString `json:"riskAtMinLot,omitempty"`   // bucket_low: all-in risk of the broker minimum lot
	Model          FlexString `json:"model,omitempty"`          // llm_timeout / router events
	TimeoutSeconds FlexString `json:"timeoutSeconds,omitempty"` // llm_timeout: engine wait (router timeout x attempts + margin)
	// RouterTimeoutSeconds is the router's per-model timeoutSeconds behind TimeoutSeconds.
	RouterTimeoutSeconds FlexString `json:"routerTimeoutSeconds,omitempty"`
	BrokerCode           FlexString `json:"brokerCode,omitempty"` // order_rejected / requote
	// BotID / BotName name the owner of the position or the bot behind the event
	// ("mm_hunter" | "hyper_scalper" | "trend_runner" | "ai_autopilot"). They win over Source
	// and PositionOrigin for the "Sumber" / "Pemicu" label of WhatsApp messages.
	BotID   string `json:"botId,omitempty"`
	BotName string `json:"botName,omitempty"`
	// PositionOrigin is the engine origin of the position: PYTHON_BOT | AI_AUTOPILOT | MANUAL | EXTERNAL_MCP | EXTERNAL.
	PositionOrigin string `json:"positionOrigin,omitempty"`
	// Actor is set when somebody other than the owner acted: "ai_autopilot" watching a bot's position.
	Actor string `json:"actor,omitempty"`
	// Partial marks a close of part of the position. RemainingVolume is what is still open;
	// FloatingPnL, StopLoss and TakeProfit then describe that remainder.
	Partial         bool   `json:"partial,omitempty"`
	RemainingVolume string `json:"remainingVolume,omitempty"`
}

const maxNotificationRecipients = 25

var (
	// ErrInvalidNotificationConfig indicates invalid WhatsApp notification configuration.
	ErrInvalidNotificationConfig = errors.New("tradingx: invalid whatsapp notification config")

	safeWASessionRe = regexp.MustCompile(`^[A-Za-z0-9_.:-]{1,100}$`)
	digitsOnlyRe    = regexp.MustCompile(`^[0-9]{7,15}$`)
	safeWAJidRe     = regexp.MustCompile(`^[0-9A-Za-z._-]{5,64}@(c\.us|g\.us|s\.whatsapp\.net)$`)
)

// DefaultWANotificationConfig returns the default disabled notification config.
func DefaultWANotificationConfig() WANotificationConfig {
	return WANotificationConfig{
		Enabled:     false,
		WASession:   "",
		Recipients:  []string{},
		NotifyOpen:  true,
		NotifyClose: true,
		NotifySLTP:  true,
	}
}

// NormalizeWARecipient cleans a user-supplied phone number or WhatsApp JID.
// Local Indonesian mobile numbers starting with "08" (9-15 digits) are normalized to "628...".
func NormalizeWARecipient(raw string) (string, error) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return "", fmt.Errorf("%w: empty recipient", ErrInvalidNotificationConfig)
	}
	if strings.Contains(s, "@") {
		if !safeWAJidRe.MatchString(s) {
			return "", fmt.Errorf("%w: invalid WhatsApp JID %q", ErrInvalidNotificationConfig, s)
		}
		return s, nil
	}
	var b strings.Builder
	for _, r := range s {
		switch {
		case r >= '0' && r <= '9':
			b.WriteRune(r)
		case r == '+' || r == ' ' || r == '-' || r == '(' || r == ')' || r == '.':
		default:
			return "", fmt.Errorf("%w: invalid character in phone number %q", ErrInvalidNotificationConfig, s)
		}
	}
	digits := b.String()
	switch {
	case strings.HasPrefix(digits, "620") && len(digits) >= 11:
		digits = "62" + digits[3:] // "+62 0812..." typed by habit
	case strings.HasPrefix(digits, "00") && len(digits) > 9:
		digits = digits[2:] // international "00" prefix
	case strings.HasPrefix(digits, "0") && len(digits) >= 8 && len(digits) <= 15:
		digits = "62" + digits[1:]
	}
	if !digitsOnlyRe.MatchString(digits) {
		return "", fmt.Errorf("%w: phone number %q must contain 7-15 digits (e.g. 6281234567890)", ErrInvalidNotificationConfig, s)
	}
	return digits, nil
}

// RecipientToChatID converts a normalized recipient into an OpenWA chatId.
func RecipientToChatID(recipient string) string {
	r := strings.TrimSpace(recipient)
	if strings.Contains(r, "@") {
		return r
	}
	return r + "@c.us"
}

// ValidateWANotificationConfig normalizes and validates a WANotificationConfig.
func ValidateWANotificationConfig(in WANotificationConfig) (WANotificationConfig, error) {
	return ValidateWANotificationConfigWith(in, 0)
}

// ValidateWANotificationConfigWith is ValidateWANotificationConfig that also accepts
// extraRecipients stored in the per-recipient table when enabling notifications.
func ValidateWANotificationConfigWith(in WANotificationConfig, extraRecipients int) (WANotificationConfig, error) {
	out := WANotificationConfig{
		Enabled:     in.Enabled,
		WASession:   strings.TrimSpace(in.WASession),
		Recipients:  make([]string, 0, len(in.Recipients)),
		NotifyOpen:  in.NotifyOpen,
		NotifyClose: in.NotifyClose,
		NotifySLTP:  in.NotifySLTP,
		UpdatedAt:   in.UpdatedAt,
	}
	if out.WASession != "" && !safeWASessionRe.MatchString(out.WASession) {
		return WANotificationConfig{}, fmt.Errorf("%w: invalid waSession %q", ErrInvalidNotificationConfig, out.WASession)
	}
	seen := make(map[string]struct{}, len(in.Recipients))
	for _, raw := range in.Recipients {
		if strings.TrimSpace(raw) == "" {
			continue
		}
		norm, err := NormalizeWARecipient(raw)
		if err != nil {
			return WANotificationConfig{}, err
		}
		if _, dup := seen[norm]; dup {
			continue
		}
		seen[norm] = struct{}{}
		out.Recipients = append(out.Recipients, norm)
		if len(out.Recipients) > maxNotificationRecipients {
			return WANotificationConfig{}, fmt.Errorf("%w: maximum %d recipients allowed", ErrInvalidNotificationConfig, maxNotificationRecipients)
		}
	}
	if out.Enabled {
		if out.WASession == "" {
			return WANotificationConfig{}, fmt.Errorf("%w: select a WhatsApp session before enabling notifications", ErrInvalidNotificationConfig)
		}
		if len(out.Recipients) == 0 && extraRecipients == 0 {
			return WANotificationConfig{}, fmt.Errorf("%w: add at least one recipient phone number before enabling notifications", ErrInvalidNotificationConfig)
		}
	}
	return out, nil
}

// LoadWANotificationConfig reads the singleton WhatsApp notification config from SQLite.
func LoadWANotificationConfig(ctx context.Context, db *sql.DB) (WANotificationConfig, error) {
	if db == nil {
		return DefaultWANotificationConfig(), nil
	}
	var (
		enabledInt     int
		waSession      string
		recipientsJSON string
		notifyOpenInt  int
		notifyCloseInt int
		notifySLTPInt  int
		updatedAt      int64
	)
	err := db.QueryRowContext(ctx, `
		SELECT enabled, wa_session, recipients, notify_open, notify_close, notify_sltp, updated_at
		FROM trading_wa_notifications WHERE id = 1`,
	).Scan(&enabledInt, &waSession, &recipientsJSON, &notifyOpenInt, &notifyCloseInt, &notifySLTPInt, &updatedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return DefaultWANotificationConfig(), nil
	}
	if err != nil {
		return DefaultWANotificationConfig(), err
	}
	var recipients []string
	if strings.TrimSpace(recipientsJSON) != "" {
		_ = json.Unmarshal([]byte(recipientsJSON), &recipients)
	}
	if recipients == nil {
		recipients = []string{}
	}
	return WANotificationConfig{
		Enabled:     enabledInt != 0,
		WASession:   waSession,
		Recipients:  recipients,
		NotifyOpen:  notifyOpenInt != 0,
		NotifyClose: notifyCloseInt != 0,
		NotifySLTP:  notifySLTPInt != 0,
		UpdatedAt:   updatedAt,
	}, nil
}

// SaveWANotificationConfig validates and upserts the singleton WhatsApp notification config.
func SaveWANotificationConfig(ctx context.Context, db *sql.DB, in WANotificationConfig) (WANotificationConfig, error) {
	return SaveWANotificationConfigWith(ctx, db, in, 0)
}

// SaveWANotificationConfigWith is SaveWANotificationConfig counting extraRecipients (table rows) toward the enable check.
func SaveWANotificationConfigWith(ctx context.Context, db *sql.DB, in WANotificationConfig, extraRecipients int) (WANotificationConfig, error) {
	cfg, err := ValidateWANotificationConfigWith(in, extraRecipients)
	if err != nil {
		return WANotificationConfig{}, err
	}
	cfg.UpdatedAt = time.Now().Unix()
	recBytes, err := json.Marshal(cfg.Recipients)
	if err != nil {
		return WANotificationConfig{}, err
	}
	boolInt := func(v bool) int {
		if v {
			return 1
		}
		return 0
	}
	_, err = db.ExecContext(ctx, `
		INSERT INTO trading_wa_notifications (
			id, enabled, wa_session, recipients, notify_open, notify_close, notify_sltp, updated_at
		) VALUES (1, ?, ?, ?, ?, ?, ?, ?)
		ON CONFLICT(id) DO UPDATE SET
			enabled      = excluded.enabled,
			wa_session   = excluded.wa_session,
			recipients   = excluded.recipients,
			notify_open  = excluded.notify_open,
			notify_close = excluded.notify_close,
			notify_sltp  = excluded.notify_sltp,
			updated_at   = excluded.updated_at`,
		boolInt(cfg.Enabled), cfg.WASession, string(recBytes),
		boolInt(cfg.NotifyOpen), boolInt(cfg.NotifyClose), boolInt(cfg.NotifySLTP), cfg.UpdatedAt,
	)
	if err != nil {
		return WANotificationConfig{}, err
	}
	return cfg, nil
}

func formatIDRInteger(absVal float64) string {
	n := int64(math.Round(math.Abs(absVal)))
	digits := strconv.FormatInt(n, 10)
	if len(digits) <= 3 {
		return digits
	}
	var out []byte
	rem := len(digits) % 3
	if rem > 0 {
		out = append(out, digits[:rem]...)
	}
	for i := rem; i < len(digits); i += 3 {
		if len(out) > 0 {
			out = append(out, '.')
		}
		out = append(out, digits[i:i+3]...)
	}
	return string(out)
}

func formatSignedMoney(raw, currency string) (string, int) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return "", 0
	}
	cur := strings.ToUpper(strings.TrimSpace(currency))
	cleanNum := s
	negPrefix := false
	if strings.HasPrefix(cleanNum, "-") {
		negPrefix = true
		cleanNum = strings.TrimSpace(strings.TrimPrefix(cleanNum, "-"))
	} else if strings.HasPrefix(cleanNum, "+") {
		cleanNum = strings.TrimSpace(strings.TrimPrefix(cleanNum, "+"))
	}
	cleanNum = strings.TrimPrefix(cleanNum, "$")
	if negPrefix {
		cleanNum = "-" + cleanNum
	}
	if val, err := strconv.ParseFloat(cleanNum, 64); err == nil && !math.IsNaN(val) && !math.IsInf(val, 0) {
		isZero := val == 0 ||
			(moneyDecimals(cur) == 0 && math.Abs(val) < 0.5) ||
			(moneyDecimals(cur) != 0 && math.Abs(val) < 0.005)
		if isZero {
			switch {
			case cur == "" || cur == "USD":
				return "$0.00", 0
			case cur == "IDR":
				return "Rp 0", 0
			default:
				return fmt.Sprintf("%.*f %s", moneyDecimals(cur), 0.0, cur), 0
			}
		}
		sign := 1
		prefix := "+"
		if val < 0 {
			sign = -1
			prefix = "-"
		}
		absVal := math.Abs(val)
		switch {
		case cur == "" || cur == "USD":
			return fmt.Sprintf("%s$%.2f", prefix, absVal), sign
		case cur == "IDR":
			return fmt.Sprintf("%sRp %s", prefix, formatIDRInteger(absVal)), sign
		default:
			return fmt.Sprintf("%s%.*f %s", prefix, moneyDecimals(cur), absVal, cur), sign
		}
	}

	s = strings.TrimPrefix(s, "$")
	if strings.HasPrefix(s, "-") {
		clean := strings.TrimPrefix(strings.TrimPrefix(s, "-"), "$")
		if clean == "0" || clean == "0.00" {
			return "$0.00", 0
		}
		return "-$" + clean, -1
	}
	clean := strings.TrimPrefix(strings.TrimPrefix(s, "+"), "$")
	if clean == "0" || clean == "0.00" {
		return "$" + clean, 0
	}
	return "+$" + clean, 1
}

func formatBalanceMoney(raw, currency string) string {
	s := strings.TrimSpace(strings.TrimPrefix(strings.TrimSpace(raw), "$"))
	if s == "" {
		return ""
	}
	cur := strings.ToUpper(strings.TrimSpace(currency))
	if val, err := strconv.ParseFloat(s, 64); err == nil && !math.IsNaN(val) && !math.IsInf(val, 0) {
		switch {
		case cur == "" || cur == "USD":
			return fmt.Sprintf("$%.2f", val)
		case cur == "IDR":
			if val < 0 {
				return fmt.Sprintf("-Rp %s", formatIDRInteger(-val))
			}
			return fmt.Sprintf("Rp %s", formatIDRInteger(val))
		default:
			return fmt.Sprintf("%.*f %s", moneyDecimals(cur), val, cur)
		}
	}
	if cur == "" || cur == "USD" {
		return "$" + s
	}
	if cur == "IDR" {
		return "Rp " + s
	}
	return s + " " + cur
}

func isGenericInternalReason(reason string) bool {
	switch strings.ToLower(strings.TrimSpace(reason)) {
	case "", "close", "sl_triggered", "tp_triggered", "stop_out", "broker_close",
		"sl_close", "tp_close", "manual_close", "ai_close", "broker", "[sl]", "[tp]",
		"modify_sltp", "trading_modify_sltp", "modify_order", "remove_tp",
		"trading_remove_tp", "place_order", "close_position", "manual":
		return true
	default:
		return false
	}
}

// FormatInstrumentLabel formats a raw or broker-suffixed instrument symbol into a
// human-readable display pair (e.g. "XAUUSDm" -> "XAU/USD", "BTCUSD" -> "BTC/USD").
// Empty input defaults to "XAU/USD".
func FormatInstrumentLabel(raw string) string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return "XAU/USD"
	}
	compact := strings.ReplaceAll(strings.ToUpper(trimmed), "/", "")
	switch {
	case strings.HasPrefix(compact, "XAUUSD"):
		return "XAU/USD"
	case strings.HasPrefix(compact, "BTCUSD"):
		return "BTC/USD"
	case strings.HasPrefix(compact, "ETHUSD"):
		return "ETH/USD"
	case strings.HasPrefix(compact, "EURUSD"):
		return "EUR/USD"
	default:
		return trimmed
	}
}

// FormatTradeNotificationMessage formats a concise, readable WhatsApp alert for open/close/SL-TP events.
func FormatTradeNotificationMessage(ev TradeNotificationEvent) string {
	return FormatTradeNotificationMessageFX(ev, nil)
}

// parseMoneyFloat parses "+1.90", "-$2.10" or "190.00" into a float.
func parseMoneyFloat(raw string) (float64, bool) {
	s := strings.TrimSpace(raw)
	neg := false
	if strings.HasPrefix(s, "-") {
		neg = true
		s = strings.TrimSpace(strings.TrimPrefix(s, "-"))
	} else {
		s = strings.TrimSpace(strings.TrimPrefix(s, "+"))
	}
	s = strings.TrimPrefix(s, "$")
	v, err := strconv.ParseFloat(s, 64)
	if err != nil || math.IsNaN(v) || math.IsInf(v, 0) {
		return 0, false
	}
	if neg {
		v = -v
	}
	return v, true
}

// moneyWithIDR renders an amount in the account currency plus its IDR equivalent, e.g.
// "+$1,90 (≈ Rp 31.350)" or "+190,00 USC (≈ Rp 31.350)". The IDR part is left out for IDR accounts.
// Without a converter, a rate, or a parseable non-zero amount it returns fallback unchanged.
func moneyWithIDR(fx IDRConverter, raw, currency, fallback string, signed bool) string {
	if fx == nil || fallback == "" {
		return fallback
	}
	val, ok := parseMoneyFloat(raw)
	if !ok || val == 0 {
		return fallback
	}
	cur := normCurrency(currency)
	primary := formatMoneyIndo(val, cur, signed)
	if cur == "IDR" {
		return primary
	}
	idr, _, _, err := fx.Convert(val, cur)
	if err != nil || math.IsNaN(idr) || math.IsInf(idr, 0) {
		return fallback
	}
	return fmt.Sprintf("%s (≈ %s)", primary, fxrate.FormatIDR(idr))
}

// FormatTradeNotificationMessageFX is FormatTradeNotificationMessage with IDR equivalents for
// PnL and balance values when fx can convert them.
func FormatTradeNotificationMessageFX(ev TradeNotificationEvent, fx IDRConverter) string {
	if isGenericNotificationEvent(ev.Event) {
		return formatGenericNotification(ev, fx)
	}
	side := sideLabel(ev.Side)
	var lines []string
	add := func(format string, args ...any) { lines = append(lines, fmt.Sprintf(format, args...)) }
	money := func(raw string) string {
		text, _ := formatSignedMoney(raw, ev.Currency)
		return moneyWithIDR(fx, raw, ev.Currency, text, true)
	}
	switch ev.Event {
	case "position_opened":
		badge := "🟢"
		if side == "Sell" {
			badge = "🔴"
		}
		add("%s", tradeTitle(ev, badge, "Open Posisi", side))
		if lot := lotText(ev.Volume); lot != "" {
			add("• Lot: *%s*", lot)
		}
		if ev.EntryPrice != "" {
			add("• Entry: *%s*", ev.EntryPrice)
		}
		if ev.StopLoss != "" || ev.TakeProfit != "" {
			add("• SL / TP: %s / %s", orDash(ev.StopLoss), orDash(ev.TakeProfit))
		}
		if strings.EqualFold(strings.TrimSpace(ev.Source), "pending") {
			add("• Dari pending order")
		}
		if by := otherActor(ev); by != "" {
			add("• Oleh: %s", by)
		}

	case "sltp_modified":
		badge, action := sltpAction(ev.ChangeKind)
		add("%s", tradeTitle(ev, badge, action, side))

		oldSL := strings.TrimSpace(ev.OldStopLoss)
		newSL := strings.TrimSpace(ev.StopLoss)
		switch {
		case oldSL != "" && newSL == "":
			add("• SL: %s → *Dicabut*", oldSL)
		case newSL != "" && oldSL != newSL:
			add("• SL: %s → *%s*", orDash(oldSL), newSL)
		case newSL != "":
			add("• SL: %s", newSL)
		}
		oldTP := strings.TrimSpace(ev.OldTakeProfit)
		newTP := strings.TrimSpace(ev.TakeProfit)
		if strings.EqualFold(newTP, "REMOVED") {
			newTP = ""
		}
		switch {
		case oldTP != "" && newTP == "":
			add("• TP: %s → *Dicabut*", oldTP)
		case newTP != "" && oldTP != newTP:
			add("• TP: %s → *%s*", orDash(oldTP), newTP)
		case newTP != "":
			add("• TP: %s", newTP)
		}
		if locked, sign := formatSignedMoney(ev.LockedPnL, ev.Currency); locked != "" {
			if sign >= 0 {
				add("• Terkunci di SL: *%s* (perkiraan bersih)", money(ev.LockedPnL))
			} else {
				add("• Risiko di SL: *%s*", money(ev.LockedPnL))
			}
		}
		lot := lotText(ev.Volume)
		switch {
		case lot != "" && ev.EntryPrice != "":
			add("• Posisi: %s lot @ %s", lot, ev.EntryPrice)
		case lot != "":
			add("• Lot: %s", lot)
		case ev.EntryPrice != "":
			add("• Entry: %s", ev.EntryPrice)
		}
		floating := money(ev.FloatingPnL)
		switch {
		case ev.CurrentPrice != "" && floating != "":
			add("• Harga kini: %s, floating *%s*", ev.CurrentPrice, floating)
		case ev.CurrentPrice != "":
			add("• Harga kini: %s", ev.CurrentPrice)
		case floating != "":
			add("• Floating: *%s*", floating)
		}
		if by := otherActor(ev); by != "" {
			add("• Oleh: %s", by)
		}
		if note := noteText(ev); note != "" {
			add("• Catatan: %s", note)
		}

	case "autopilot_schedule":
		kind := strings.ToLower(strings.TrimSpace(ev.ChangeKind))
		header := "⏹️ *AI AUTOPILOT BERHENTI (JADWAL)*"
		triggerLabel := "⏰ Jadwal Aktif Berakhir"
		switch kind {
		case "started":
			header = "🟢 *AI AUTOPILOT AKTIF (JADWAL)*"
			triggerLabel = "⏰ Auto-Start Jadwal Aktif"
		case "resumed":
			header = "🟢 *AI AUTOPILOT DILANJUTKAN (JADWAL)*"
			triggerLabel = "⏰ Masuk Jendela Jadwal Baru"
		case "winding_down":
			header = "⏳ *JADWAL AUTOPILOT BERAKHIR (WINDING DOWN)*"
			triggerLabel = "⏰ Jadwal Aktif Berakhir"
		}
		lines = append(lines, header)
		lines = append(lines, fmt.Sprintf("• Instrumen: *%s*", FormatInstrumentLabel(ev.Instrument)))
		if sw := strings.TrimSpace(ev.ScheduleWindow); sw != "" {
			lines = append(lines, fmt.Sprintf("• Jadwal Aktif: *%s*", sw))
		}
		if kind == "winding_down" && ev.OpenPositions > 0 {
			lines = append(lines, fmt.Sprintf("• Posisi Terbuka: *%d* (dikawal sampai selesai, tanpa entry baru)", ev.OpenPositions))
		}
		lines = append(lines, fmt.Sprintf("• Pemicu: %s", triggerLabel))
		if !isGenericInternalReason(ev.Reason) {
			lines = append(lines, fmt.Sprintf("• Catatan: %s", strings.TrimSpace(ev.Reason)))
		}

	default:
		if dir := sideLabel(ev.Direction); dir != "" {
			side = dir
		}
		_, pnlSign := formatSignedMoney(ev.NetPnL, ev.Currency)
		badge := "⚪"
		if pnlSign < 0 {
			badge = "🔻"
		} else if pnlSign > 0 {
			badge = "✅"
		}
		trigger := closeTrigger(ev)
		partial := ev.Partial || strings.EqualFold(strings.TrimSpace(ev.ExitReason), "TP_PARTIAL")
		lot := lotText(ev.Volume)
		if partial {
			action := "Close Sebagian"
			if pnlSign > 0 || trigger == "tp" {
				badge, action = "🎯", "Partial TP"
			}
			add("%s", tradeTitle(ev, badge, action, side))
		} else {
			if b := closeBadge(trigger); b != "" {
				badge = b
			}
			add("%s", tradeTitle(ev, badge, "Close Posisi", side))
			add("• Status: *%s*", closeStatusLabel(ev, trigger))
			if lot != "" {
				add("• Lot: *%s*", lot)
			}
		}
		if partial && lot != "" {
			add("• Ditutup: *%s lot*", lot)
		}
		if ev.EntryPrice != "" && ev.ExitPrice != "" {
			add("• Harga: %s → *%s*", ev.EntryPrice, ev.ExitPrice)
		} else if ev.ExitPrice != "" {
			add("• Harga close: *%s*", ev.ExitPrice)
		}
		if pnl := money(ev.NetPnL); pnl != "" {
			add("• Net PnL: *%s*", pnl)
		}
		if partial {
			if left := lotText(ev.RemainingVolume); left != "" {
				line := fmt.Sprintf("• Masih running: *%s lot*", left)
				if floating := money(ev.FloatingPnL); floating != "" {
					line += fmt.Sprintf(", floating *%s*", floating)
				}
				lines = append(lines, line)
				if ev.StopLoss != "" || ev.TakeProfit != "" {
					add("• SL / TP: %s / %s", orDash(ev.StopLoss), orDash(ev.TakeProfit))
				}
			}
		}
		if bal := formatBalanceMoney(ev.Balance, ev.Currency); bal != "" {
			add("• Saldo: %s", moneyWithIDR(fx, ev.Balance, ev.Currency, bal, false))
		}
		if partial {
			if by := closeActor(ev, trigger); by != "" && by != EventOwnerLabel(ev) {
				add("• Oleh: %s", by)
			}
		}
		if note := noteText(ev); note != "" {
			add("• Catatan: %s", note)
		}
	}
	if ev.PositionID != "" {
		lines = append(lines, fmt.Sprintf("• ID: `%s`", ev.PositionID))
	}
	return strings.Join(lines, "\n")
}

// tradeTitle is the first line of a trade message, the part a phone shows in its notification:
// who, what, side and instrument.
func tradeTitle(ev TradeNotificationEvent, badge, action, side string) string {
	parts := make([]string, 0, 4)
	for _, p := range []string{EventOwnerLabel(ev), action, side, FormatInstrumentLabel(ev.Instrument)} {
		if p != "" {
			parts = append(parts, p)
		}
	}
	return badge + " *" + strings.Join(parts, " ") + "*"
}

func sideLabel(raw string) string {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "buy":
		return "Buy"
	case "sell":
		return "Sell"
	}
	return ""
}

// lotText returns the lot size, or "" when it is missing or zero: no trade has zero lots.
func lotText(raw string) string {
	raw = strings.TrimSpace(raw)
	if v, err := strconv.ParseFloat(raw, 64); err != nil || v <= 0 {
		return ""
	}
	return raw
}

func orDash(s string) string {
	if s = strings.TrimSpace(s); s == "" {
		return "-"
	}
	return s
}

// noteText is the reason without the name of the owner or actor in front of it.
func noteText(ev TradeNotificationEvent) string {
	note := strings.TrimSpace(ev.Reason)
	for _, name := range []string{EventOwnerLabel(ev), otherActor(ev), "AI Autopilot"} {
		if name != "" {
			note = strings.TrimSpace(strings.TrimPrefix(note, name+":"))
		}
	}
	if isGenericInternalReason(note) {
		return ""
	}
	return note
}

func sltpAction(changeKind string) (badge, action string) {
	switch strings.ToLower(strings.TrimSpace(changeKind)) {
	case "break_even":
		return "🛡️", "Break Even"
	case "sl_plus":
		return "🔒", "SL+ Kunci Profit"
	case "sl_tighten":
		return "🔧", "SL Diperketat"
	case "tp_removed":
		return "🚀", "TP Dicabut"
	case "tp_adjusted":
		return "🎯", "Ubah TP"
	}
	return "⚙️", "Ubah SL/TP"
}

// closeTrigger resolves why a position closed: exitReason, then closeTrigger, then source.
func closeTrigger(ev TradeNotificationEvent) string {
	trigger := exitReasonTrigger(strings.ToUpper(strings.TrimSpace(ev.ExitReason)))
	if trigger == "" {
		trigger = strings.ToLower(strings.TrimSpace(ev.CloseTrigger))
	}
	if trigger == "" {
		switch src := strings.ToLower(strings.TrimSpace(ev.Source)); src {
		case "ai_agent", "autopilot", "bot", "mcp":
			trigger = "ai_close"
		case "manual":
			trigger = "manual_close"
		default:
			trigger = src
		}
	}
	// Older engines report a Python bot's own close as manual_close / MANUAL_CLOSE.
	if isPythonBotSource(ev.Source) && (trigger == "manual_close" || trigger == "python_bot") {
		trigger = "bot_close"
	}
	return trigger
}

func closeBadge(trigger string) string {
	switch trigger {
	case "tp":
		return "🎯"
	case "sl_plus":
		return "🔒"
	case "break_even":
		return "🛡️"
	case "sl":
		return "🛑"
	case "stop_out":
		return "⚠️"
	case "kill_switch":
		return "🚨"
	}
	return ""
}

// closeActor names who closed the position, "" when a price level or an unknown party did.
func closeActor(ev TradeNotificationEvent, trigger string) string {
	switch trigger {
	case "bot_close":
		if owner := EventOwnerLabel(ev); owner != "" {
			return owner
		}
		return "Bot Python"
	case "ai_close":
		if strings.EqualFold(strings.TrimSpace(ev.Source), "mcp") {
			return "Agen MCP"
		}
		return "AI Autopilot"
	case "manual_close":
		return "Manual"
	case "broker":
		return "Exness (di luar Nyxholm)"
	}
	return ""
}

// exitReasonTrigger maps a canonical exitReason onto the legacy closeTrigger vocabulary.
// It returns "" for UNKNOWN or unrecognized values so the caller falls back to closeTrigger.
func exitReasonTrigger(exitReason string) string {
	switch exitReason {
	case "SL_HIT":
		return "sl"
	case "SL_PLUS_HIT":
		return "sl_plus"
	case "BE_HIT":
		return "break_even"
	case "TP_HIT", "TP_PARTIAL":
		return "tp"
	case "AI_CLOSE":
		return "ai_close"
	case "MANUAL_CLOSE":
		return "manual_close"
	case "BOT_CLOSE":
		return "bot_close"
	case "STOP_OUT":
		return "stop_out"
	case "KILL_SWITCH":
		return "kill_switch"
	default:
		return ""
	}
}

// closeStatusLabel is the short Indonesian close status shown under the close title.
func closeStatusLabel(ev TradeNotificationEvent, trigger string) string {
	switch trigger {
	case "sl":
		return "Kena Stop Loss"
	case "sl_plus":
		return "Kena SL+ (profit terkunci)"
	case "break_even":
		return "Kena Break Even"
	case "tp":
		return "Take Profit"
	case "stop_out":
		return "Stop Out Margin"
	case "kill_switch":
		return "Kill Switch"
	}
	if by := closeActor(ev, trigger); by != "" {
		return "Ditutup " + by
	}
	return "Ditutup, pemicu tidak tercatat"
}
