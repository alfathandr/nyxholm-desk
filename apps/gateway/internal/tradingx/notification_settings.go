package tradingx

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
)

// Notification categories a user can choose.
const (
	CategoryExecution     = "execution"
	CategoryRatchet       = "ratchet"
	CategoryAuditCooldown = "audit_cooldown"
	CategorySystemHealth  = "system_health"
	CategoryDailyReport   = "daily_report"
	CategoryAlarm         = "alarm"
)

// AllWACategories lists every valid category in display order.
var AllWACategories = []string{CategoryExecution, CategoryRatchet, CategoryAuditCooldown, CategorySystemHealth, CategoryDailyReport, CategoryAlarm}

var (
	// ErrInvalidNotificationConfig marks settings the user has to correct.
	ErrInvalidNotificationConfig = errors.New("tradingx: invalid notification settings")

	digitsOnlyRe = regexp.MustCompile(`^[0-9]{8,15}$`)
)

// MaxWANumbersPerAccount limits how many WhatsApp numbers can be attached to a single Exness account.
const MaxWANumbersPerAccount = 10

// NotificationSettings are the WhatsApp settings of one user or one Exness account.
type NotificationSettings struct {
	AccountID  string   `json:"accountId,omitempty"`
	Enabled    bool     `json:"enabled"`
	Number     string   `json:"number"`            // first number for backwards compatibility, "" when not set
	Numbers    []string `json:"numbers,omitempty"` // digits with country code, up to MaxWANumbersPerAccount
	Categories []string `json:"categories"`
	UpdatedAt  int64    `json:"updatedAt"`
}

// Wants reports whether an event of category is sent.
func (s NotificationSettings) Wants(category string) bool {
	return slices.Contains(s.Categories, category)
}

// EffectiveNumbers returns the normalized list of recipients, falling back to Number if Numbers is empty.
func (s NotificationSettings) EffectiveNumbers() []string {
	if len(s.Numbers) > 0 {
		return s.Numbers
	}
	if strings.TrimSpace(s.Number) != "" {
		return []string{strings.TrimSpace(s.Number)}
	}
	return []string{}
}

// NormalizePhones cleans, validates, deduplicates, and caps a slice of phone numbers.
func NormalizePhones(raw []string) ([]string, error) {
	out := make([]string, 0, len(raw))
	seen := make(map[string]bool, len(raw))
	for _, r := range raw {
		if strings.TrimSpace(r) == "" {
			continue
		}
		n, err := NormalizePhone(r)
		if err != nil {
			return nil, err
		}
		if seen[n] {
			continue
		}
		seen[n] = true
		out = append(out, n)
	}
	if len(out) > MaxWANumbersPerAccount {
		return nil, fmt.Errorf("%w: maximal %d nomor WhatsApp per akun Exness", ErrInvalidNotificationConfig, MaxWANumbersPerAccount)
	}
	return out, nil
}

func validateCategories(in []string) ([]string, error) {
	out := []string{}
	for _, c := range AllWACategories {
		if slices.Contains(in, c) {
			out = append(out, c)
		}
	}
	for _, c := range in {
		if !ValidCategory(c) {
			return nil, fmt.Errorf("%w: unknown category %q", ErrInvalidNotificationConfig, c)
		}
	}
	return out, nil
}

// LoadNotificationSettings reads the settings of the owner in ctx. Off, with every category, until they save.
func LoadNotificationSettings(ctx context.Context, db *sql.DB) (NotificationSettings, error) {
	out := NotificationSettings{Numbers: []string{}, Categories: slices.Clone(AllWACategories)}
	var on int
	var cats string
	err := db.QueryRowContext(ctx, `SELECT enabled, number, categories, updated_at FROM notification_settings WHERE user_id = $1`,
		owner.From(ctx)).Scan(&on, &out.Number, &cats, &out.UpdatedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return out, nil
	}
	if err != nil {
		return NotificationSettings{}, err
	}
	out.Enabled, out.Categories = on != 0, []string{}
	if strings.TrimSpace(out.Number) != "" {
		out.Numbers = []string{out.Number}
	}
	return out, json.Unmarshal([]byte(cats), &out.Categories)
}

// SaveNotificationSettings checks and stores the settings of the owner in ctx.
func SaveNotificationSettings(ctx context.Context, db *sql.DB, in NotificationSettings) (NotificationSettings, error) {
	rawNums := in.Numbers
	if len(rawNums) == 0 && strings.TrimSpace(in.Number) != "" {
		rawNums = []string{in.Number}
	}
	nums, err := NormalizePhones(rawNums)
	if err != nil {
		return NotificationSettings{}, err
	}
	if in.Enabled && len(nums) == 0 {
		return NotificationSettings{}, fmt.Errorf("%w: number is empty", ErrInvalidNotificationConfig)
	}
	catsOut, err := validateCategories(in.Categories)
	if err != nil {
		return NotificationSettings{}, err
	}
	out := NotificationSettings{Enabled: in.Enabled, Numbers: nums, Categories: catsOut, UpdatedAt: time.Now().Unix()}
	if len(nums) > 0 {
		out.Number = nums[0]
	}
	cats, _ := json.Marshal(out.Categories)
	_, err = db.ExecContext(ctx, `INSERT INTO notification_settings (user_id, enabled, number, categories, updated_at) VALUES ($1,$2,$3,$4,$5)
		ON CONFLICT(user_id) DO UPDATE SET enabled=excluded.enabled, number=excluded.number, categories=excluded.categories, updated_at=excluded.updated_at`,
		owner.From(ctx), b2i(out.Enabled), out.Number, string(cats), out.UpdatedAt)
	return out, err
}

// LoadAccountNotificationSettings reads WhatsApp settings for one Exness account of the owner in ctx.
// If no account-specific row exists yet, it falls back to the user's legacy notification_settings row.
func LoadAccountNotificationSettings(ctx context.Context, db *sql.DB, accountID string) (NotificationSettings, error) {
	accountID = strings.TrimSpace(accountID)
	if accountID == "" {
		return LoadNotificationSettings(ctx, db)
	}
	var on int
	var numsRaw, catsRaw string
	var updatedAt int64
	err := db.QueryRowContext(ctx,
		`SELECT enabled, numbers, categories, updated_at FROM exness_notification_settings WHERE account_id = $1 AND user_id = $2`,
		accountID, owner.From(ctx)).Scan(&on, &numsRaw, &catsRaw, &updatedAt)
	if errors.Is(err, sql.ErrNoRows) {
		def, derr := LoadNotificationSettings(ctx, db)
		if derr != nil {
			return NotificationSettings{}, derr
		}
		def.AccountID = accountID
		return def, nil
	}
	if err != nil {
		return NotificationSettings{}, err
	}
	nums := []string{}
	if err := json.Unmarshal([]byte(numsRaw), &nums); err != nil {
		nums = []string{}
	}
	cats := []string{}
	if err := json.Unmarshal([]byte(catsRaw), &cats); err != nil {
		cats = []string{}
	}
	out := NotificationSettings{
		AccountID:  accountID,
		Enabled:    on != 0,
		Numbers:    nums,
		Categories: cats,
		UpdatedAt:  updatedAt,
	}
	if len(nums) > 0 {
		out.Number = nums[0]
	}
	return out, nil
}

// SaveAccountNotificationSettings validates and stores WhatsApp settings for one Exness account of the owner in ctx.
func SaveAccountNotificationSettings(ctx context.Context, db *sql.DB, accountID string, in NotificationSettings) (NotificationSettings, error) {
	accountID = strings.TrimSpace(accountID)
	if accountID == "" {
		return SaveNotificationSettings(ctx, db, in)
	}
	rawNums := in.Numbers
	if len(rawNums) == 0 && strings.TrimSpace(in.Number) != "" {
		rawNums = []string{in.Number}
	}
	nums, err := NormalizePhones(rawNums)
	if err != nil {
		return NotificationSettings{}, err
	}
	if in.Enabled && len(nums) == 0 {
		return NotificationSettings{}, fmt.Errorf("%w: minimal satu nomor WhatsApp diperlukan", ErrInvalidNotificationConfig)
	}
	catsOut, err := validateCategories(in.Categories)
	if err != nil {
		return NotificationSettings{}, err
	}
	out := NotificationSettings{
		AccountID:  accountID,
		Enabled:    in.Enabled,
		Numbers:    nums,
		Categories: catsOut,
		UpdatedAt:  time.Now().Unix(),
	}
	if len(nums) > 0 {
		out.Number = nums[0]
	}
	numsJSON, _ := json.Marshal(out.Numbers)
	catsJSON, _ := json.Marshal(out.Categories)
	_, err = db.ExecContext(ctx, `INSERT INTO exness_notification_settings (account_id, user_id, enabled, numbers, categories, updated_at)
		VALUES ($1,$2,$3,$4,$5,$6)
		ON CONFLICT(account_id) DO UPDATE SET enabled=excluded.enabled, numbers=excluded.numbers, categories=excluded.categories, updated_at=excluded.updated_at
		WHERE exness_notification_settings.user_id = excluded.user_id`,
		accountID, owner.From(ctx), b2i(out.Enabled), string(numsJSON), string(catsJSON), out.UpdatedAt)
	return out, err
}

// MaskWARecipients formats a masked summary of one or more WhatsApp recipients.
func MaskWARecipients(numbers []string) string {
	masked := make([]string, 0, len(numbers))
	for _, n := range numbers {
		if strings.TrimSpace(n) != "" {
			masked = append(masked, MaskWARecipient(n))
		}
	}
	return strings.Join(masked, ", ")
}

// NormalizePhone cleans a phone number typed by a user. Groups and other WhatsApp ids are refused.
// Local Indonesian mobile numbers starting with "08" (9-15 digits) are normalized to "628...".
func NormalizePhone(raw string) (string, error) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return "", fmt.Errorf("%w: number is empty", ErrInvalidNotificationConfig)
	}
	var b strings.Builder
	for _, r := range s {
		switch {
		case r >= '0' && r <= '9':
			b.WriteRune(r)
		case r == '+' || r == ' ' || r == '-' || r == '(' || r == ')' || r == '.':
		default:
			return "", fmt.Errorf("%w: invalid character in phone number", ErrInvalidNotificationConfig)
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
		return "", fmt.Errorf("%w: phone number must contain 8-15 digits (e.g. 6281234567890)", ErrInvalidNotificationConfig)
	}
	return digits, nil
}

// MaskWARecipient hides the middle of a number, e.g. "6281234564821" -> "+62 812-••••-4821".
func MaskWARecipient(number string) string {
	n := strings.TrimSpace(number)
	if at := strings.Index(n, "@"); at >= 0 {
		local := n[:at]
		tail := local
		if len(tail) > 4 {
			tail = tail[len(tail)-4:]
		}
		kind := "Kontak"
		if strings.HasSuffix(n, "@g.us") {
			kind = "Grup"
		}
		return kind + " ••••" + tail
	}
	if len(n) < 8 {
		return "••••"
	}
	last := n[len(n)-4:]
	if strings.HasPrefix(n, "62") && len(n) >= 10 {
		return "+62 " + n[2:5] + "-••••-" + last
	}
	return "+" + n[:2] + " ••••-" + last
}

// ValidCategory reports whether c is a known category.
func ValidCategory(c string) bool {
	for _, v := range AllWACategories {
		if v == c {
			return true
		}
	}
	return false
}

func b2i(v bool) int {
	if v {
		return 1
	}
	return 0
}

// EventCategory maps an engine event name to a notification category.
func EventCategory(event string) (string, bool) {
	e := strings.ToLower(strings.TrimSpace(event))
	switch e {
	case "position_opened", "position_closed", "position_partial", "position_partially_closed", "autopilot_schedule", KillSwitchEvent:
		return CategoryExecution, true
	case "sltp_modified", "ratchet":
		return CategoryRatchet, true
	case "feed_stale", "order_rejected", "requote", "llm_timeout", "router_fallback", "llm_all_failed", "bucket_low", "bot_error":
		return CategorySystemHealth, true
	case "price_alarm", "margin_low":
		return CategoryAlarm, true
	case "daily_journal":
		return CategoryDailyReport, true
	}
	for _, p := range []string{"audit", "cooldown", "reevaluation", "ratchet_"} {
		if strings.HasPrefix(e, p) {
			if p == "ratchet_" {
				return CategoryRatchet, true
			}
			return CategoryAuditCooldown, true
		}
	}
	return "", false
}

// KillSwitchEvent is raised by the gateway when the kill switch is used from the web.
const KillSwitchEvent = "kill_switch"

// SkipBySeverity reports whether the event must not be sent: INFO is only for daily reports.
func SkipBySeverity(severity, category string) bool {
	return strings.EqualFold(strings.TrimSpace(severity), "info") && category != CategoryDailyReport
}
