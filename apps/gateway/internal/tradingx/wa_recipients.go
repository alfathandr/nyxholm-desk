package tradingx

import (
	"context"
	"crypto/rand"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"
)

// WA notification categories a recipient can subscribe to.
const (
	CategoryExecution     = "execution"
	CategoryRatchet       = "ratchet"
	CategoryAuditCooldown = "audit_cooldown"
	CategorySystemHealth  = "system_health"
	CategoryDailyReport   = "daily_report"
)

// AllWACategories lists every valid category in display order.
var AllWACategories = []string{CategoryExecution, CategoryRatchet, CategoryAuditCooldown, CategorySystemHealth, CategoryDailyReport}

// Account scopes.
const (
	ScopeAll      = "all"
	ScopeSelected = "selected"
)

// ErrRecipientNotFound is returned when a recipient id does not exist.
var ErrRecipientNotFound = errors.New("tradingx: whatsapp recipient not found")

// WARecipient is one WhatsApp destination with its own routing rules.
type WARecipient struct {
	ID           string   `json:"id"`
	Label        string   `json:"label"`
	Number       string   `json:"-"` // normalized digits or JID; never serialized
	Enabled      bool     `json:"enabled"`
	AccountScope string   `json:"accountScope"`
	AccountIDs   []string `json:"accountIds"`
	Categories   []string `json:"categories"`
	CreatedAt    int64    `json:"createdAt"`
	UpdatedAt    int64    `json:"updatedAt"`
}

// WARecipientInput is the writable part of a recipient. Number may be empty on update (keeps the stored one).
type WARecipientInput struct {
	Label        string   `json:"label"`
	Number       string   `json:"number"`
	Enabled      *bool    `json:"enabled,omitempty"`
	AccountScope string   `json:"accountScope"`
	AccountIDs   []string `json:"accountIds"`
	Categories   []string `json:"categories"`
}

// NormalizePhoneInput is the forgiving phone normalizer used by recipients (alias of NormalizeWARecipient).
func NormalizePhoneInput(raw string) (string, error) { return NormalizeWARecipient(raw) }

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

func newRecipientID() string {
	b := make([]byte, 16)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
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

// ValidateRecipientInput normalizes the input. The returned Number is empty when in.Number is blank.
func ValidateRecipientInput(in WARecipientInput) (WARecipient, error) {
	bad := func(format string, a ...any) (WARecipient, error) {
		return WARecipient{}, fmt.Errorf("%w: %s", ErrInvalidNotificationConfig, fmt.Sprintf(format, a...))
	}
	out := WARecipient{Enabled: true, Label: strings.TrimSpace(in.Label)}
	if in.Enabled != nil {
		out.Enabled = *in.Enabled
	}
	if len([]rune(out.Label)) > 60 {
		return bad("label maksimal 60 karakter")
	}
	if strings.TrimSpace(in.Number) != "" {
		num, err := NormalizeWARecipient(in.Number)
		if err != nil {
			return WARecipient{}, err
		}
		out.Number = num
	}
	switch in.AccountScope {
	case "", ScopeAll:
		out.AccountScope = ScopeAll
	case ScopeSelected:
		out.AccountScope = ScopeSelected
	default:
		return bad("accountScope must be all or selected")
	}
	out.AccountIDs = []string{}
	seen := map[string]struct{}{}
	for _, id := range in.AccountIDs {
		id = strings.TrimSpace(id)
		if id == "" {
			continue
		}
		if _, ok := seen[id]; ok {
			continue
		}
		seen[id] = struct{}{}
		out.AccountIDs = append(out.AccountIDs, id)
	}
	if out.AccountScope == ScopeAll {
		out.AccountIDs = []string{}
	} else if len(out.AccountIDs) == 0 {
		return bad("pilih minimal satu akun Exness atau gunakan Semua Akun")
	}
	out.Categories = []string{}
	seenC := map[string]struct{}{}
	for _, c := range in.Categories {
		if !ValidCategory(c) {
			return bad("unknown category %q", c)
		}
		if _, ok := seenC[c]; ok {
			continue
		}
		seenC[c] = struct{}{}
		out.Categories = append(out.Categories, c)
	}
	return out, nil
}

func b2i(v bool) int {
	if v {
		return 1
	}
	return 0
}

func scanRecipient(sc interface{ Scan(...any) error }) (WARecipient, error) {
	var (
		r       WARecipient
		en      int
		idsJSON string
		catJSON string
	)
	if err := sc.Scan(&r.ID, &r.Label, &r.Number, &en, &r.AccountScope, &idsJSON, &catJSON, &r.CreatedAt, &r.UpdatedAt); err != nil {
		return WARecipient{}, err
	}
	r.Enabled = en != 0
	_ = json.Unmarshal([]byte(idsJSON), &r.AccountIDs)
	_ = json.Unmarshal([]byte(catJSON), &r.Categories)
	if r.AccountIDs == nil {
		r.AccountIDs = []string{}
	}
	// Categories that no longer exist are dropped so an old recipient can still be edited.
	r.Categories = slices.DeleteFunc(r.Categories, func(c string) bool { return !ValidCategory(c) })
	if r.Categories == nil {
		r.Categories = []string{}
	}
	return r, nil
}

const recipientCols = `id, label, number, enabled, account_scope, account_ids, categories, created_at, updated_at`

// ListWARecipients returns all recipients ordered by creation.
func ListWARecipients(ctx context.Context, db *sql.DB) ([]WARecipient, error) {
	if db == nil {
		return []WARecipient{}, nil
	}
	rows, err := db.QueryContext(ctx, `SELECT `+recipientCols+` FROM trading_wa_recipients ORDER BY created_at, seq`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []WARecipient{}
	for rows.Next() {
		r, err := scanRecipient(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, r)
	}
	return out, rows.Err()
}

// GetWARecipient loads one recipient.
func GetWARecipient(ctx context.Context, db *sql.DB, id string) (WARecipient, error) {
	r, err := scanRecipient(db.QueryRowContext(ctx, `SELECT `+recipientCols+` FROM trading_wa_recipients WHERE id = $1`, id))
	if errors.Is(err, sql.ErrNoRows) {
		return WARecipient{}, ErrRecipientNotFound
	}
	return r, err
}

func writeRecipient(ctx context.Context, db *sql.DB, r WARecipient, insert bool) error {
	ids, _ := json.Marshal(r.AccountIDs)
	cats, _ := json.Marshal(r.Categories)
	if insert {
		_, err := db.ExecContext(ctx, `INSERT INTO trading_wa_recipients (`+recipientCols+`) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)`,
			r.ID, r.Label, r.Number, b2i(r.Enabled), r.AccountScope, string(ids), string(cats), r.CreatedAt, r.UpdatedAt)
		return err
	}
	_, err := db.ExecContext(ctx, `UPDATE trading_wa_recipients SET label=$1, number=$2, enabled=$3, account_scope=$4, account_ids=$5, categories=$6, updated_at=$7 WHERE id=$8`,
		r.Label, r.Number, b2i(r.Enabled), r.AccountScope, string(ids), string(cats), r.UpdatedAt, r.ID)
	return err
}

// CreateWARecipient validates and inserts a recipient (max 25, number unique).
func CreateWARecipient(ctx context.Context, db *sql.DB, in WARecipientInput) (WARecipient, error) {
	r, err := ValidateRecipientInput(in)
	if err != nil {
		return WARecipient{}, err
	}
	if r.Number == "" {
		return WARecipient{}, fmt.Errorf("%w: nomor wajib diisi", ErrInvalidNotificationConfig)
	}
	existing, err := ListWARecipients(ctx, db)
	if err != nil {
		return WARecipient{}, err
	}
	if len(existing) >= maxNotificationRecipients {
		return WARecipient{}, fmt.Errorf("%w: maximum %d recipients allowed", ErrInvalidNotificationConfig, maxNotificationRecipients)
	}
	for _, e := range existing {
		if e.Number == r.Number {
			return WARecipient{}, fmt.Errorf("%w: nomor sudah terdaftar sebagai %q", ErrInvalidNotificationConfig, e.Label)
		}
	}
	if r.Label == "" {
		r.Label = fmt.Sprintf("Penerima %d", len(existing)+1)
	}
	r.ID = newRecipientID()
	r.CreatedAt = time.Now().Unix()
	r.UpdatedAt = r.CreatedAt
	if err := writeRecipient(ctx, db, r, true); err != nil {
		return WARecipient{}, err
	}
	return r, nil
}

// UpdateWARecipient replaces label, scope, categories (and number when provided).
func UpdateWARecipient(ctx context.Context, db *sql.DB, id string, in WARecipientInput) (WARecipient, error) {
	cur, err := GetWARecipient(ctx, db, id)
	if err != nil {
		return WARecipient{}, err
	}
	r, err := ValidateRecipientInput(in)
	if err != nil {
		return WARecipient{}, err
	}
	r.ID, r.CreatedAt = cur.ID, cur.CreatedAt
	if in.Enabled == nil {
		r.Enabled = cur.Enabled
	}
	if r.Number == "" {
		r.Number = cur.Number
	} else if r.Number != cur.Number {
		all, err := ListWARecipients(ctx, db)
		if err != nil {
			return WARecipient{}, err
		}
		for _, e := range all {
			if e.ID != id && e.Number == r.Number {
				return WARecipient{}, fmt.Errorf("%w: nomor sudah terdaftar sebagai %q", ErrInvalidNotificationConfig, e.Label)
			}
		}
	}
	if r.Label == "" {
		r.Label = cur.Label
	}
	r.UpdatedAt = time.Now().Unix()
	if err := writeRecipient(ctx, db, r, false); err != nil {
		return WARecipient{}, err
	}
	return r, nil
}

// SetWARecipientEnabled flips the enabled flag.
func SetWARecipientEnabled(ctx context.Context, db *sql.DB, id string, enabled bool) (WARecipient, error) {
	res, err := db.ExecContext(ctx, `UPDATE trading_wa_recipients SET enabled=$1, updated_at=$2 WHERE id=$3`, b2i(enabled), time.Now().Unix(), id)
	if err != nil {
		return WARecipient{}, err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return WARecipient{}, ErrRecipientNotFound
	}
	return GetWARecipient(ctx, db, id)
}

// DeleteWARecipient removes a recipient.
func DeleteWARecipient(ctx context.Context, db *sql.DB, id string) error {
	res, err := db.ExecContext(ctx, `DELETE FROM trading_wa_recipients WHERE id=$1`, id)
	if err != nil {
		return err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return ErrRecipientNotFound
	}
	return nil
}

// EventCategory maps an engine event name to a notification category.
func EventCategory(event string) (string, bool) {
	e := strings.ToLower(strings.TrimSpace(event))
	switch e {
	case "position_opened", "position_closed", "position_partial", "position_partially_closed", "autopilot_schedule", ManualOrderActionEvent:
		return CategoryExecution, true
	case "sltp_modified", "ratchet":
		return CategoryRatchet, true
	case "feed_stale", "order_rejected", "requote", "llm_timeout", "router_fallback", "llm_all_failed", "bucket_low", "bot_error":
		return CategorySystemHealth, true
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

// ManualOrderActionEvent is the gateway raised event for a manual order action in real mode (ADR-0023).
const ManualOrderActionEvent = "manual_order_action"

// SkipBySeverity reports whether the event must not be sent: INFO is only for daily reports.
func SkipBySeverity(severity, category string) bool {
	return strings.EqualFold(strings.TrimSpace(severity), "info") && category != CategoryDailyReport
}

// RecipientWants reports whether r should receive an event of category for accountID.
func RecipientWants(r WARecipient, category, accountID string) bool {
	if !r.Enabled {
		return false
	}
	okCat := false
	for _, c := range r.Categories {
		if c == category {
			okCat = true
			break
		}
	}
	if !okCat {
		return false
	}
	if r.AccountScope != ScopeSelected {
		return true
	}
	for _, id := range r.AccountIDs {
		if id != "" && id == accountID {
			return true
		}
	}
	return false
}

// SelectRecipients filters recipients for an event.
func SelectRecipients(all []WARecipient, category, accountID string) []WARecipient {
	out := make([]WARecipient, 0, len(all))
	for _, r := range all {
		if RecipientWants(r, category, accountID) {
			out = append(out, r)
		}
	}
	return out
}

// LegacyCategories derives per-recipient categories from the legacy global flags.
func LegacyCategories(open, closeFlag, sltp bool) []string {
	cats := []string{}
	if open || closeFlag {
		cats = append(cats, CategoryExecution)
	}
	if sltp {
		cats = append(cats, CategoryRatchet)
	}
	return append(cats, CategoryAuditCooldown, CategorySystemHealth, CategoryDailyReport)
}

// SyncLegacyWARecipients applies the legacy PUT /config recipients array to the table:
// numbers not present are added (scope all), numbers missing from the list are removed.
// An empty list is a no-op so the per-recipient UI stays authoritative.
func SyncLegacyWARecipients(ctx context.Context, db *sql.DB, cfg WANotificationConfig) error {
	if db == nil || len(cfg.Recipients) == 0 {
		return nil
	}
	existing, err := ListWARecipients(ctx, db)
	if err != nil {
		return err
	}
	want := map[string]struct{}{}
	have := map[string]WARecipient{}
	for _, e := range existing {
		have[e.Number] = e
	}
	for _, n := range cfg.Recipients {
		want[n] = struct{}{}
	}
	for _, e := range existing {
		if _, ok := want[e.Number]; !ok {
			if err := DeleteWARecipient(ctx, db, e.ID); err != nil {
				return err
			}
		}
	}
	for _, n := range cfg.Recipients {
		if _, ok := have[n]; ok {
			continue
		}
		if _, err := CreateWARecipient(ctx, db, WARecipientInput{
			Number: n, AccountScope: ScopeAll, Categories: LegacyCategories(cfg.NotifyOpen, cfg.NotifyClose, cfg.NotifySLTP),
		}); err != nil {
			return err
		}
	}
	return nil
}
