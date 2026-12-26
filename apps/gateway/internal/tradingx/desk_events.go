package tradingx

import (
	"context"
	"crypto/rand"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
)

// Desk event severities.
const (
	DeskSeverityCritical   = "CRITICAL"
	DeskSeverityActionable = "ACTIONABLE"
	DeskSeverityInfo       = "INFO"
)

// WhatsApp delivery statuses recorded on a desk event.
const (
	DeliveryNotApplicable = "not_applicable"
	DeliveryQueued        = "queued"
	DeliverySent          = "sent"
	DeliveryPartial       = "partial"
	DeliveryFailed        = "failed"
	DeliverySkippedInfo   = "skipped_info"
	DeliveryDisabled      = "disabled"
)

// DeskEventRetention is how long desk events are kept.
const DeskEventRetention = 180 * 24 * time.Hour

// WIB is the fixed UTC+7 zone used for every desk timestamp.
var WIB = time.FixedZone("WIB", 7*3600)

const deskTSLayout = "2006-01-02T15:04:05.000Z"

// DeskEvent is one row of the desk event log.
type DeskEvent struct {
	UserID            string          `json:"-"` // owner of the engine that reported it
	ID                string          `json:"id"`
	TS                string          `json:"ts"`
	TSWib             string          `json:"tsWib"`
	WibDate           string          `json:"wibDate"`
	AccountID         string          `json:"accountId"`
	AccountAlias      string          `json:"accountAlias"`
	AccountType       string          `json:"accountType"`
	Instrument        string          `json:"instrument"`
	Category          string          `json:"category"`
	Event             string          `json:"event"`
	Severity          string          `json:"severity"`
	StructuredPayload json.RawMessage `json:"structuredPayload"`
	RenderedMessage   string          `json:"renderedMessage"`
	Composer          string          `json:"composer"`
	WADeliveryStatus  string          `json:"waDeliveryStatus"`
	WADeliveryDetail  json.RawMessage `json:"waDeliveryDetail"`
	CreatedAt         int64           `json:"createdAt"`
}

// DeskSettings are the runtime switches of the desk event pipeline.
type DeskSettings struct {
	ComposerEnabled bool  `json:"composerEnabled"`
	SendInfoToWA    bool  `json:"sendInfoToWa"`
	UpdatedAt       int64 `json:"updatedAt,omitempty"`
}

// DeskSeverity maps the engine severity (info|warning|critical, empty = important) to the desk scale.
func DeskSeverity(sev string) string {
	switch strings.ToLower(strings.TrimSpace(sev)) {
	case "critical":
		return DeskSeverityCritical
	case "info":
		return DeskSeverityInfo
	default:
		return DeskSeverityActionable
	}
}

// FormatTSWib renders t as "YYYY-MM-DD HH:mm:ss WIB".
func FormatTSWib(t time.Time) string { return t.In(WIB).Format("2006-01-02 15:04:05") + " WIB" }

const crockford = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

var (
	ulidMu   sync.Mutex
	ulidLast int64
	ulidRand [10]byte
)

// NewDeskEventID returns a 26 character ULID (monotonic within the process, sortable by creation time).
func NewDeskEventID(now time.Time) string {
	ulidMu.Lock()
	defer ulidMu.Unlock()
	ms := now.UnixMilli()
	if ms <= ulidLast {
		ms = ulidLast
		for i := len(ulidRand) - 1; i >= 0; i-- {
			ulidRand[i]++
			if ulidRand[i] != 0 {
				break
			}
		}
	} else {
		ulidLast = ms
		_, _ = rand.Read(ulidRand[:])
	}
	var out [26]byte
	t := uint64(ms)
	for i := 9; i >= 0; i-- {
		out[i] = crockford[t&31]
		t >>= 5
	}
	var bits uint32
	var nbits uint
	idx := 10
	for _, b := range ulidRand {
		bits = bits<<8 | uint32(b)
		nbits += 8
		for nbits >= 5 {
			out[idx] = crockford[(bits>>(nbits-5))&31]
			idx++
			nbits -= 5
		}
	}
	return string(out[:])
}

// NewDeskEvent fills the time and id fields of a fresh event.
func NewDeskEvent(now time.Time) DeskEvent {
	now = now.UTC()
	return DeskEvent{
		ID:                NewDeskEventID(now),
		TS:                now.Format(deskTSLayout),
		TSWib:             FormatTSWib(now),
		WibDate:           now.In(WIB).Format("2006-01-02"),
		StructuredPayload: json.RawMessage(`{}`),
		Composer:          "deterministic",
		WADeliveryStatus:  DeliveryNotApplicable,
		WADeliveryDetail:  json.RawMessage(`{}`),
		CreatedAt:         now.Unix(),
	}
}

func rawOrEmpty(r json.RawMessage) string {
	if len(r) == 0 || !json.Valid(r) {
		return "{}"
	}
	return string(r)
}

// InsertDeskEvent writes ev. It never contacts WhatsApp: callers log first, dispatch later.
func InsertDeskEvent(ctx context.Context, db *sql.DB, ev DeskEvent) error {
	if db == nil {
		return errors.New("tradingx: nil db")
	}
	_, err := db.ExecContext(ctx, `
		INSERT INTO desk_events (id, ts, ts_wib, wib_date, account_id, account_alias, account_type, instrument,
			category, event, severity, structured_payload, rendered_message, composer,
			wa_delivery_status, wa_delivery_detail, created_at, user_id)
		VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18)`,
		ev.ID, ev.TS, ev.TSWib, ev.WibDate, ev.AccountID, ev.AccountAlias, ev.AccountType, ev.Instrument,
		ev.Category, ev.Event, ev.Severity, rawOrEmpty(ev.StructuredPayload), ev.RenderedMessage, ev.Composer,
		ev.WADeliveryStatus, rawOrEmpty(ev.WADeliveryDetail), ev.CreatedAt, ev.UserID)
	return err
}

// UpdateDeskEventMessage stores the final rendered text and the composer that produced it.
func UpdateDeskEventMessage(ctx context.Context, db *sql.DB, id, message, composer string) error {
	_, err := db.ExecContext(ctx, `UPDATE desk_events SET rendered_message=$1, composer=$2 WHERE id=$3`, message, composer, id)
	return err
}

// UpdateDeskEventDelivery stores the WhatsApp delivery outcome.
func UpdateDeskEventDelivery(ctx context.Context, db *sql.DB, id, status string, detail any) error {
	b, err := json.Marshal(detail)
	if err != nil || detail == nil {
		b = []byte("{}")
	}
	_, err = db.ExecContext(ctx, `UPDATE desk_events SET wa_delivery_status=$1, wa_delivery_detail=$2 WHERE id=$3`, status, string(b), id)
	return err
}

// DeskEventQuery filters ListDeskEvents.
type DeskEventQuery struct {
	AccountID string
	Category  string
	Severity  string
	DateWib   string // YYYY-MM-DD
	From      string // RFC3339 or YYYY-MM-DD (WIB day start)
	To        string // RFC3339 or YYYY-MM-DD (WIB day end, inclusive)
	Q         string
	Limit     int
	Cursor    string // id of the last row of the previous page
}

// ErrInvalidDeskQuery marks a bad filter value.
var ErrInvalidDeskQuery = errors.New("tradingx: invalid desk event query")

// ErrDeskEventNotFound is returned when an id does not exist.
var ErrDeskEventNotFound = errors.New("tradingx: desk event not found")

func parseDeskBound(raw string, endOfDay bool) (string, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return "", nil
	}
	if t, err := time.Parse(time.RFC3339, raw); err == nil {
		return t.UTC().Format(deskTSLayout), nil
	}
	if t, err := time.ParseInLocation("2006-01-02", raw, WIB); err == nil {
		if endOfDay {
			t = t.Add(24*time.Hour - time.Millisecond)
		}
		return t.UTC().Format(deskTSLayout), nil
	}
	return "", fmt.Errorf("%w: invalid time %q", ErrInvalidDeskQuery, raw)
}

func escapeLike(s string) string {
	r := strings.NewReplacer(`\`, `\\`, `%`, `\%`, `_`, `\_`)
	return r.Replace(s)
}

// ListDeskEvents returns the events of the owner in ctx, newest first plus the cursor of the next page ("" when exhausted).
func ListDeskEvents(ctx context.Context, db *sql.DB, q DeskEventQuery) ([]DeskEvent, string, error) {
	var where []string
	var args []any
	filter := func(condition string, value any) {
		args = append(args, value)
		where = append(where, condition+"$"+strconv.Itoa(len(args)))
	}
	filter("user_id = ", owner.From(ctx))
	if v := strings.TrimSpace(q.AccountID); v != "" {
		filter("account_id = ", v)
	}
	if v := strings.TrimSpace(q.Category); v != "" {
		if !ValidCategory(v) {
			return nil, "", fmt.Errorf("%w: unknown category %q", ErrInvalidDeskQuery, v)
		}
		filter("category = ", v)
	}
	if v := strings.ToUpper(strings.TrimSpace(q.Severity)); v != "" {
		if v != DeskSeverityCritical && v != DeskSeverityActionable && v != DeskSeverityInfo {
			return nil, "", fmt.Errorf("%w: unknown severity %q", ErrInvalidDeskQuery, q.Severity)
		}
		filter("severity = ", v)
	}
	if v := strings.TrimSpace(q.DateWib); v != "" {
		if _, err := time.Parse("2006-01-02", v); err != nil {
			return nil, "", fmt.Errorf("%w: dateWib must be YYYY-MM-DD", ErrInvalidDeskQuery)
		}
		filter("wib_date = ", v)
	}
	from, err := parseDeskBound(q.From, false)
	if err != nil {
		return nil, "", err
	}
	if from != "" {
		filter("ts >= ", from)
	}
	to, err := parseDeskBound(q.To, true)
	if err != nil {
		return nil, "", err
	}
	if to != "" {
		filter("ts <= ", to)
	}
	if v := strings.TrimSpace(q.Q); v != "" {
		filter("rendered_message ILIKE ", "%"+escapeLike(v)+"%")
	}
	if v := strings.TrimSpace(q.Cursor); v != "" {
		filter("id < ", v)
	}
	limit := q.Limit
	if limit <= 0 {
		limit = 50
	}
	if limit > 200 {
		limit = 200
	}
	sqlText := `SELECT id, ts, ts_wib, wib_date, account_id, account_alias, account_type, instrument, category, event, severity,
		structured_payload, rendered_message, composer, wa_delivery_status, wa_delivery_detail, created_at FROM desk_events`
	sqlText += " WHERE " + strings.Join(where, " AND ")
	args = append(args, limit+1)
	sqlText += " ORDER BY id DESC LIMIT $" + strconv.Itoa(len(args))
	rows, err := db.QueryContext(ctx, sqlText, args...)
	if err != nil {
		return nil, "", err
	}
	defer rows.Close()
	out := make([]DeskEvent, 0, limit)
	for rows.Next() {
		ev, err := scanDeskEvent(rows)
		if err != nil {
			return nil, "", err
		}
		out = append(out, ev)
	}
	if err := rows.Err(); err != nil {
		return nil, "", err
	}
	next := ""
	if len(out) > limit {
		out = out[:limit]
		next = out[len(out)-1].ID
	}
	return out, next, nil
}

func scanDeskEvent(sc interface{ Scan(...any) error }) (DeskEvent, error) {
	var ev DeskEvent
	var payload, detail string
	if err := sc.Scan(&ev.ID, &ev.TS, &ev.TSWib, &ev.WibDate, &ev.AccountID, &ev.AccountAlias, &ev.AccountType, &ev.Instrument,
		&ev.Category, &ev.Event, &ev.Severity, &payload, &ev.RenderedMessage, &ev.Composer, &ev.WADeliveryStatus, &detail, &ev.CreatedAt); err != nil {
		return DeskEvent{}, err
	}
	ev.StructuredPayload = json.RawMessage(rawOrEmpty(json.RawMessage(payload)))
	ev.WADeliveryDetail = json.RawMessage(rawOrEmpty(json.RawMessage(detail)))
	return ev, nil
}

// GetDeskEvent returns one event of the owner in ctx or ErrDeskEventNotFound.
func GetDeskEvent(ctx context.Context, db *sql.DB, id string) (DeskEvent, error) {
	row := db.QueryRowContext(ctx, `SELECT id, ts, ts_wib, wib_date, account_id, account_alias, account_type, instrument, category, event, severity,
		structured_payload, rendered_message, composer, wa_delivery_status, wa_delivery_detail, created_at FROM desk_events WHERE id = $1 AND user_id = $2`, strings.TrimSpace(id), owner.From(ctx))
	ev, err := scanDeskEvent(row)
	if errors.Is(err, sql.ErrNoRows) {
		return DeskEvent{}, ErrDeskEventNotFound
	}
	return ev, err
}

// CleanupDeskEvents deletes events older than retention (0 = DeskEventRetention) and returns the row count.
func CleanupDeskEvents(ctx context.Context, db *sql.DB, now time.Time, retention time.Duration) (int64, error) {
	if retention <= 0 {
		retention = DeskEventRetention
	}
	cutoff := now.UTC().Add(-retention).Format(deskTSLayout)
	res, err := db.ExecContext(ctx, `DELETE FROM desk_events WHERE ts < $1`, cutoff)
	if err != nil {
		return 0, err
	}
	return res.RowsAffected()
}

// LoadDeskSettings reads the desk settings (defaults when the row is missing).
func LoadDeskSettings(ctx context.Context, db *sql.DB) (DeskSettings, error) {
	if db == nil {
		return DeskSettings{}, nil
	}
	var c, s int
	var at int64
	err := db.QueryRowContext(ctx, `SELECT composer_enabled, send_info_to_wa, updated_at FROM desk_event_settings WHERE id = 1`).Scan(&c, &s, &at)
	if errors.Is(err, sql.ErrNoRows) {
		return DeskSettings{}, nil
	}
	if err != nil {
		return DeskSettings{}, err
	}
	return DeskSettings{ComposerEnabled: c != 0, SendInfoToWA: s != 0, UpdatedAt: at}, nil
}

// SaveDeskSettings upserts the desk settings.
func SaveDeskSettings(ctx context.Context, db *sql.DB, in DeskSettings) (DeskSettings, error) {
	in.UpdatedAt = time.Now().Unix()
	_, err := db.ExecContext(ctx, `
		INSERT INTO desk_event_settings (id, composer_enabled, send_info_to_wa, updated_at) VALUES (1, $1, $2, $3)
		ON CONFLICT(id) DO UPDATE SET composer_enabled=excluded.composer_enabled, send_info_to_wa=excluded.send_info_to_wa, updated_at=excluded.updated_at`,
		b2i(in.ComposerEnabled), b2i(in.SendInfoToWA), in.UpdatedAt)
	if err != nil {
		return DeskSettings{}, err
	}
	return in, nil
}

// AccountTypeLabel renders an Exness account type + currency, e.g. "Cent USC", "Standard USD".
func AccountTypeLabel(accountType, currency string) string {
	cur := strings.ToUpper(strings.TrimSpace(currency))
	t := strings.ToLower(strings.TrimSpace(accountType))
	name := ""
	switch t {
	case "standard", "std":
		name = "Standard"
	case "cent", "standard_cent":
		name = "Cent"
	case "pro":
		name = "Pro"
	case "raw", "raw_spread":
		name = "Raw Spread"
	case "zero":
		name = "Zero"
	case "", "auto":
		if strings.HasSuffix(cur, "C") && len(cur) == 3 {
			name = "Cent"
		}
	default:
		name = strings.ToUpper(t[:1]) + t[1:]
	}
	switch {
	case name != "" && cur != "":
		return name + " " + cur
	case name != "":
		return name
	default:
		return cur
	}
}
