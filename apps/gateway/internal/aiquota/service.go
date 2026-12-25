package aiquota

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/events"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/monitor"
)

const (
	maxAccounts      = 32
	activePollEvery  = 4 * time.Minute
	inactivePollWait = 12 * time.Hour
	minManualGap     = 20 * time.Second
	historyRetention = 7 * 24 * time.Hour
)

// Service manages multi-account AI subscription quota connections, polling, history, SSE updates, and alerts.
type Service struct {
	DB                      *sql.DB
	Env                     *crypto.Envelope
	HTTP                    *http.Client
	Hub                     *events.Hub
	Log                     *slog.Logger
	Endpoints               Endpoints
	AntigravityClientID     string
	AntigravityClientSecret string
	Now                     func() time.Time
	PollEvery               time.Duration // overrides activePollEvery when > 0 (tests)

	mu       sync.Mutex
	oauth    map[string]oauthSession
	pending  map[string]pendingCred
	inFlight map[string]chan struct{}
}

// New constructs a Service with default live provider endpoints.
func New(db *sql.DB, env *crypto.Envelope, hc *http.Client, hub *events.Hub, log *slog.Logger) *Service {
	return &Service{
		DB:        db,
		Env:       env,
		HTTP:      hc,
		Hub:       hub,
		Log:       log,
		Endpoints: DefaultEndpoints(),
		Now:       time.Now,
		oauth:     map[string]oauthSession{},
		pending:   map[string]pendingCred{},
		inFlight:  map[string]chan struct{}{},
	}
}

func aad(id string) []byte { return []byte("aiquota:" + id) }

type accountRow struct {
	ID                 string
	Provider           string
	Label              string
	Color              string
	EncCreds           []byte
	AuthMode           string
	HasRefresh         int
	Visibility         string
	RenewsAt           int64
	AlertThreshold     int
	AlertOnReset       int
	SubscriptionStatus string
	PlanName           string
	SnapshotJSON       string
	LastCheckedAt      int64
	LastOkAt           int64
	LastError          string
	BackoffUntil       int64
	Consecutive429     int
	LastAlertPct       int
	LastPrimaryPct     float64
	LastRenewNotified  int64
	Position           int
	CreatedAt          int64
}

func (r accountRow) view() AccountView {
	var snap *Snapshot
	if r.SnapshotJSON != "" {
		var s Snapshot
		if json.Unmarshal([]byte(r.SnapshotJSON), &s) == nil {
			if s.Windows == nil {
				s.Windows = []QuotaWindow{}
			}
			snap = &s
		}
	}
	return AccountView{
		ID:                 r.ID,
		Provider:           r.Provider,
		Label:              r.Label,
		Color:              r.Color,
		AuthMode:           r.AuthMode,
		HasRefreshToken:    r.HasRefresh != 0,
		Visibility:         r.Visibility,
		RenewsAt:           r.RenewsAt,
		AlertThreshold:     r.AlertThreshold,
		AlertOnReset:       r.AlertOnReset != 0,
		SubscriptionStatus: r.SubscriptionStatus,
		PlanName:           r.PlanName,
		ShowOnDashboard:    ShouldShowOnDashboard(r.Visibility, r.SubscriptionStatus),
		Snapshot:           snap,
		LastCheckedAt:      r.LastCheckedAt,
		LastOkAt:           r.LastOkAt,
		LastError:          r.LastError,
		BackoffUntil:       r.BackoffUntil,
		Position:           r.Position,
		CreatedAt:          r.CreatedAt,
	}
}

const selectAccountCols = `id, provider, label, color, enc_creds, auth_mode, has_refresh, visibility, renews_at,
	alert_threshold, alert_on_reset, subscription_status, plan_name, snapshot_json, last_checked_at,
	last_ok_at, last_error, backoff_until, consecutive_429, last_alert_pct, last_primary_pct, last_renew_notified,
	position, created_at`

func scanAccount(scan func(dest ...any) error) (accountRow, error) {
	var r accountRow
	err := scan(
		&r.ID, &r.Provider, &r.Label, &r.Color, &r.EncCreds, &r.AuthMode, &r.HasRefresh, &r.Visibility, &r.RenewsAt,
		&r.AlertThreshold, &r.AlertOnReset, &r.SubscriptionStatus, &r.PlanName, &r.SnapshotJSON, &r.LastCheckedAt,
		&r.LastOkAt, &r.LastError, &r.BackoffUntil, &r.Consecutive429, &r.LastAlertPct, &r.LastPrimaryPct, &r.LastRenewNotified,
		&r.Position, &r.CreatedAt,
	)
	return r, err
}

// List returns all configured accounts in user-defined order (never with credentials).
func (s *Service) List(ctx context.Context) ([]AccountView, error) {
	rows, err := s.DB.QueryContext(ctx, `SELECT `+selectAccountCols+` FROM ai_quota_accounts ORDER BY position ASC, created_at ASC`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := make([]AccountView, 0)
	for rows.Next() {
		r, err := scanAccount(rows.Scan)
		if err != nil {
			return nil, err
		}
		out = append(out, r.view())
	}
	return out, rows.Err()
}

// Get returns one safe account view by id.
func (s *Service) Get(ctx context.Context, id string) (AccountView, error) {
	r, err := s.loadRow(ctx, id)
	if err != nil {
		return AccountView{}, err
	}
	return r.view(), nil
}

func (s *Service) loadRow(ctx context.Context, id string) (accountRow, error) {
	row := s.DB.QueryRowContext(ctx, `SELECT `+selectAccountCols+` FROM ai_quota_accounts WHERE id = ?`, id)
	r, err := scanAccount(row.Scan)
	if errors.Is(err, sql.ErrNoRows) {
		return accountRow{}, ErrNotFound
	}
	return r, err
}

func (s *Service) openCreds(r accountRow) (Credentials, error) {
	plain, err := s.Env.Open(r.EncCreds, aad(r.ID))
	if err != nil {
		return Credentials{}, err
	}
	var c Credentials
	if err := json.Unmarshal(plain, &c); err != nil {
		return Credentials{}, err
	}
	return c, nil
}

func (s *Service) sealCreds(id string, c Credentials) ([]byte, error) {
	b, err := json.Marshal(c) // #nosec G117 -- serialized strictly for KEK envelope encryption, never logged or returned
	if err != nil {
		return nil, err
	}
	return s.Env.Seal(b, aad(id))
}

func (s *Service) resolveInputCreds(sp Spec, creating bool) (Credentials, *Snapshot, bool, error) {
	if sp.PendingID != "" {
		c, snap, err := s.consumePending(sp.PendingID, sp.Provider)
		if err != nil {
			return Credentials{}, nil, false, err
		}
		// Allow optional User-Agent / AccountID override from spec.
		if sp.Credentials != nil {
			if strings.TrimSpace(sp.Credentials.UserAgent) != "" {
				c.UserAgent = strings.TrimSpace(sp.Credentials.UserAgent)
			}
			if strings.TrimSpace(sp.Credentials.AccountID) != "" {
				c.AccountID = strings.TrimSpace(sp.Credentials.AccountID)
			}
		}
		return c, snap, true, nil
	}
	if strings.TrimSpace(sp.RawCredential) != "" {
		c, err := ParseCredentialPaste(sp.Provider, sp.RawCredential)
		if err != nil {
			return Credentials{}, nil, false, err
		}
		if sp.Credentials != nil {
			if strings.TrimSpace(sp.Credentials.UserAgent) != "" {
				c.UserAgent = strings.TrimSpace(sp.Credentials.UserAgent)
			}
			if strings.TrimSpace(sp.Credentials.AccountID) != "" {
				c.AccountID = strings.TrimSpace(sp.Credentials.AccountID)
			}
			if strings.TrimSpace(sp.Credentials.ClientID) != "" {
				c.ClientID = strings.TrimSpace(sp.Credentials.ClientID)
			}
			if strings.TrimSpace(sp.Credentials.ClientSecret) != "" {
				c.ClientSecret = strings.TrimSpace(sp.Credentials.ClientSecret)
			}
		}
		return c, nil, true, nil
	}
	if sp.Credentials != nil {
		c := Credentials{
			AccessToken:  strings.TrimSpace(sp.Credentials.AccessToken),
			RefreshToken: strings.TrimSpace(sp.Credentials.RefreshToken),
			ExpiresAt:    sp.Credentials.ExpiresAt,
			AccountID:    strings.TrimSpace(sp.Credentials.AccountID),
			APIKey:       strings.TrimSpace(sp.Credentials.APIKey),
			ClientID:     strings.TrimSpace(sp.Credentials.ClientID),
			ClientSecret: strings.TrimSpace(sp.Credentials.ClientSecret),
			UserAgent:    strings.TrimSpace(sp.Credentials.UserAgent),
		}
		hasSecret := c.AccessToken != "" || c.RefreshToken != "" || c.APIKey != ""
		if hasSecret {
			if sp.Provider == ProviderCodex && c.AccountID == "" && c.AccessToken != "" {
				c.AccountID, _ = extractCodexJWTClaims(c.AccessToken, "")
			}
			return c, nil, true, nil
		}
	}
	if creating {
		return Credentials{}, nil, false, ErrInvalid
	}
	return Credentials{}, nil, false, nil
}

// Save creates or updates an AI quota account, seals credentials with KEK, and triggers an initial sync.
func (s *Service) Save(ctx context.Context, sp Spec) (AccountView, error) {
	creating := strings.TrimSpace(sp.ID) == ""
	sp.Provider = strings.ToLower(strings.TrimSpace(sp.Provider))
	sp.Label = strings.TrimSpace(sp.Label)
	sp.Color = strings.TrimSpace(sp.Color)
	if !ValidProvider(sp.Provider) || sp.Label == "" || len(sp.Label) > 80 || len(sp.Color) > 24 {
		return AccountView{}, ErrInvalid
	}
	vis := strings.ToLower(strings.TrimSpace(sp.Visibility))
	if vis == "" {
		vis = VisibilityAuto
	}
	if !ValidVisibility(vis) {
		return AccountView{}, ErrInvalid
	}
	threshold := 85
	if sp.AlertThreshold != nil {
		if *sp.AlertThreshold < 0 || *sp.AlertThreshold > 100 {
			return AccountView{}, ErrInvalid
		}
		threshold = *sp.AlertThreshold
	}
	alertReset := false
	if sp.AlertOnReset != nil {
		alertReset = *sp.AlertOnReset
	}

	creds, preview, hasNewCreds, err := s.resolveInputCreds(sp, creating)
	if err != nil {
		return AccountView{}, err
	}

	now := s.Now().Unix()
	var id string
	if creating {
		var n int
		if err := s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM ai_quota_accounts`).Scan(&n); err != nil {
			return AccountView{}, err
		}
		if n >= maxAccounts {
			return AccountView{}, ErrInvalid
		}
		id = uuid.NewString()
		enc, err := s.sealCreds(id, creds)
		if err != nil {
			return AccountView{}, err
		}
		subStatus := SubUnknown
		planName := ""
		snapJSON := ""
		lastChecked := int64(0)
		lastOk := int64(0)
		if preview != nil {
			snapBytes, _ := json.Marshal(preview)
			snapJSON = string(snapBytes)
			planName = preview.Plan
			if preview.Subscribed {
				subStatus = SubSubscribed
			} else {
				subStatus = SubUnsubscribed
			}
			lastChecked, lastOk = now, now
		}
		_, err = s.DB.ExecContext(ctx, `INSERT INTO ai_quota_accounts(
			id, provider, label, color, enc_creds, auth_mode, has_refresh, visibility, renews_at,
			alert_threshold, alert_on_reset, subscription_status, plan_name, snapshot_json,
			last_checked_at, last_ok_at, position, created_at
		) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`,
			id, sp.Provider, sp.Label, sp.Color, enc, creds.AuthMode(sp.Provider), b2i(creds.RefreshToken != ""),
			vis, sp.RenewsAt, threshold, b2i(alertReset), subStatus, planName, snapJSON, lastChecked, lastOk, n, now)
		if err != nil {
			return AccountView{}, err
		}
		if preview != nil {
			s.recordHistory(ctx, id, *preview, now)
		}
	} else {
		id = sp.ID
		cur, err := s.loadRow(ctx, id)
		if err != nil {
			return AccountView{}, err
		}
		if hasNewCreds {
			enc, err := s.sealCreds(id, creds)
			if err != nil {
				return AccountView{}, err
			}
			_, err = s.DB.ExecContext(ctx, `UPDATE ai_quota_accounts
				SET provider=?, label=?, color=?, enc_creds=?, auth_mode=?, has_refresh=?,
				    visibility=?, renews_at=?, alert_threshold=?, alert_on_reset=?,
				    backoff_until=0, consecutive_429=0, last_error=''
				WHERE id=?`,
				sp.Provider, sp.Label, sp.Color, enc, creds.AuthMode(sp.Provider), b2i(creds.RefreshToken != ""),
				vis, sp.RenewsAt, threshold, b2i(alertReset), id)
			if err != nil {
				return AccountView{}, err
			}
		} else {
			// Optionally update non-secret metadata fields inside credentials (UserAgent / AccountID) if provided.
			if sp.Credentials != nil && (sp.Credentials.UserAgent != "" || sp.Credentials.AccountID != "") {
				if existing, err := s.openCreds(cur); err == nil {
					if sp.Credentials.UserAgent != "" {
						existing.UserAgent = strings.TrimSpace(sp.Credentials.UserAgent)
					}
					if sp.Credentials.AccountID != "" {
						existing.AccountID = strings.TrimSpace(sp.Credentials.AccountID)
					}
					if enc, err := s.sealCreds(id, existing); err == nil {
						_, _ = s.DB.ExecContext(ctx, `UPDATE ai_quota_accounts SET enc_creds=? WHERE id=?`, enc, id)
					}
				}
			}
			_, err = s.DB.ExecContext(ctx, `UPDATE ai_quota_accounts
				SET label=?, color=?, visibility=?, renews_at=?, alert_threshold=?, alert_on_reset=?
				WHERE id=?`,
				sp.Label, sp.Color, vis, sp.RenewsAt, threshold, b2i(alertReset), id)
			if err != nil {
				return AccountView{}, err
			}
		}
	}

	// Fetch live quota immediately if not paused and we don't already have a fresh OAuth preview.
	if vis != VisibilityPaused && (preview == nil || !creating) && (creating || hasNewCreds) {
		_, _ = s.RefreshAccount(ctx, id, true, nil)
	} else {
		s.broadcast(id)
	}
	return s.Get(ctx, id)
}

// Patch updates non-secret settings (visibility toggle, alerts, renewal date, label, color).
func (s *Service) Patch(ctx context.Context, id string, p PatchSpec) (AccountView, error) {
	cur, err := s.loadRow(ctx, id)
	if err != nil {
		return AccountView{}, err
	}
	label := cur.Label
	if p.Label != nil {
		label = strings.TrimSpace(*p.Label)
		if label == "" || len(label) > 80 {
			return AccountView{}, ErrInvalid
		}
	}
	color := cur.Color
	if p.Color != nil {
		color = strings.TrimSpace(*p.Color)
		if len(color) > 24 {
			return AccountView{}, ErrInvalid
		}
	}
	vis := cur.Visibility
	if p.Visibility != nil {
		vis = strings.ToLower(strings.TrimSpace(*p.Visibility))
		if !ValidVisibility(vis) {
			return AccountView{}, ErrInvalid
		}
	}
	renewsAt := cur.RenewsAt
	if p.RenewsAt != nil {
		if *p.RenewsAt < 0 {
			return AccountView{}, ErrInvalid
		}
		renewsAt = *p.RenewsAt
	}
	threshold := cur.AlertThreshold
	if p.AlertThreshold != nil {
		if *p.AlertThreshold < 0 || *p.AlertThreshold > 100 {
			return AccountView{}, ErrInvalid
		}
		threshold = *p.AlertThreshold
	}
	alertReset := cur.AlertOnReset
	if p.AlertOnReset != nil {
		alertReset = b2i(*p.AlertOnReset)
	}

	if _, err := s.DB.ExecContext(ctx, `UPDATE ai_quota_accounts
		SET label=?, color=?, visibility=?, renews_at=?, alert_threshold=?, alert_on_reset=?
		WHERE id=?`, label, color, vis, renewsAt, threshold, alertReset, id); err != nil {
		return AccountView{}, err
	}

	// If transitioning out of paused into active/auto, refresh right away.
	if cur.Visibility == VisibilityPaused && vis != VisibilityPaused {
		_, _ = s.RefreshAccount(ctx, id, true, nil)
	} else {
		s.broadcast(id)
	}
	return s.Get(ctx, id)
}

// Delete removes an account and its cascaded history.
func (s *Service) Delete(ctx context.Context, id string) error {
	res, err := s.DB.ExecContext(ctx, `DELETE FROM ai_quota_accounts WHERE id = ?`, id)
	if err != nil {
		return err
	}
	n, _ := res.RowsAffected()
	if n == 0 {
		return ErrNotFound
	}
	s.broadcast(id)
	return nil
}

// Reorder updates the display order of accounts.
func (s *Service) Reorder(ctx context.Context, ids []string) error {
	tx, err := s.DB.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	for i, id := range ids {
		if _, err := tx.ExecContext(ctx, `UPDATE ai_quota_accounts SET position = ? WHERE id = ?`, i, id); err != nil {
			return err
		}
	}
	if err := tx.Commit(); err != nil {
		return err
	}
	s.broadcast("")
	return nil
}

// TestRaw probes unsaved credentials before storing them.
func (s *Service) TestRaw(ctx context.Context, sp Spec) (TestResult, error) {
	sp.Provider = strings.ToLower(strings.TrimSpace(sp.Provider))
	if !ValidProvider(sp.Provider) {
		return TestResult{}, ErrInvalid
	}
	creds, preview, _, err := s.resolveInputCreds(sp, true)
	if err != nil {
		return TestResult{}, err
	}
	start := time.Now()
	if preview != nil {
		return TestResult{
			OK:         true,
			LatencyMs:  time.Since(start).Milliseconds(),
			Subscribed: preview.Subscribed,
			Plan:       preview.Plan,
			Snapshot:   preview,
		}, nil
	}
	if creds.AccessToken == "" && creds.RefreshToken != "" {
		refreshed, rerr := s.refreshOAuth(ctx, sp.Provider, creds)
		if rerr != nil {
			return TestResult{
				OK:        false,
				LatencyMs: time.Since(start).Milliseconds(),
				Error:     safeErrMessage(rerr),
			}, nil
		}
		creds = refreshed
	}
	snap, err := s.probe(ctx, sp.Provider, creds)
	if err != nil {
		return TestResult{
			OK:        false,
			LatencyMs: time.Since(start).Milliseconds(),
			Error:     safeErrMessage(err),
		}, nil
	}
	return TestResult{
		OK:         true,
		LatencyMs:  time.Since(start).Milliseconds(),
		Subscribed: snap.Subscribed,
		Plan:       snap.Plan,
		Snapshot:   &snap,
	}, nil
}

// RefreshAccount fetches the latest quota for one account with in-flight deduplication,
// automatic OAuth token refresh, 429 backoff, history recording, SSE broadcast, and optional Web Push alerts.
func (s *Service) RefreshAccount(ctx context.Context, id string, force bool, notif *monitor.Notifier) (AccountView, error) {
	r, err := s.loadRow(ctx, id)
	if err != nil {
		return AccountView{}, err
	}

	now := s.Now().Unix()
	if !force {
		if r.BackoffUntil > now {
			return r.view(), nil
		}
		if r.LastCheckedAt > 0 && now-r.LastCheckedAt < int64(minManualGap.Seconds()) {
			return r.view(), nil
		}
	} else if r.BackoffUntil > now && r.Consecutive429 >= 3 {
		// Even on force refresh, protect upstream during heavy 429 storms.
		return r.view(), nil
	}

	// Singleflight deduplication per account.
	s.mu.Lock()
	if wait, busy := s.inFlight[id]; busy {
		s.mu.Unlock()
		select {
		case <-wait:
			return s.Get(ctx, id)
		case <-ctx.Done():
			return AccountView{}, ctx.Err()
		}
	}
	done := make(chan struct{})
	s.inFlight[id] = done
	s.mu.Unlock()
	defer func() {
		s.mu.Lock()
		delete(s.inFlight, id)
		close(done)
		s.mu.Unlock()
	}()

	creds, err := s.openCreds(r)
	if err != nil {
		return r.view(), err
	}

	// Proactively refresh OAuth access token if expiring within 60 seconds.
	refreshed := false
	if creds.RefreshToken != "" && creds.ExpiresAt > 0 && now >= creds.ExpiresAt-60 {
		if next, rerr := s.refreshOAuth(ctx, r.Provider, creds); rerr == nil {
			creds = next
			refreshed = true
		}
	}

	snap, err := s.probe(ctx, r.Provider, creds)
	if errors.Is(err, ErrAuth) && creds.RefreshToken != "" && !refreshed {
		if next, rerr := s.refreshOAuth(ctx, r.Provider, creds); rerr == nil {
			creds = next
			refreshed = true
			snap, err = s.probe(ctx, r.Provider, creds)
		}
	}

	if refreshed {
		if enc, serr := s.sealCreds(id, creds); serr == nil {
			_, _ = s.DB.ExecContext(ctx, `UPDATE ai_quota_accounts SET enc_creds=?, has_refresh=? WHERE id=?`, enc, b2i(creds.RefreshToken != ""), id)
		}
	}

	if err != nil {
		return s.handleRefreshError(ctx, r, err, now)
	}

	snapBytes, _ := json.Marshal(snap)
	subStatus := SubUnsubscribed
	if snap.Subscribed {
		subStatus = SubSubscribed
	}
	primaryPct, _ := extractPrimaryAndWeekly(snap)

	lastAlertPct := r.LastAlertPct
	if primaryPct >= 0 && int(primaryPct) < r.AlertThreshold {
		lastAlertPct = 0 // reset threshold latch once usage drops below threshold
	}
	if notif != nil && snap.Subscribed && r.Visibility != VisibilityPaused {
		lastAlertPct = s.evaluateAlerts(ctx, r, snap, primaryPct, lastAlertPct, notif)
	}

	_, err = s.DB.ExecContext(ctx, `UPDATE ai_quota_accounts
		SET subscription_status=?, plan_name=?, snapshot_json=?, last_checked_at=?, last_ok_at=?,
		    last_error='', backoff_until=0, consecutive_429=0, last_alert_pct=?, last_primary_pct=?
		WHERE id=?`,
		subStatus, snap.Plan, string(snapBytes), now, now, lastAlertPct, primaryPct, id)
	if err != nil {
		return AccountView{}, err
	}

	s.recordHistory(ctx, id, snap, now)
	s.broadcast(id)
	return s.Get(ctx, id)
}

func (s *Service) handleRefreshError(ctx context.Context, r accountRow, err error, now int64) (AccountView, error) {
	status := r.SubscriptionStatus
	consec429 := r.Consecutive429
	var backoff int64
	msg := safeErrMessage(err)

	var rle *RateLimitError
	switch {
	case errors.As(err, &rle):
		consec429++
		waitSec := rle.RetryAfter
		if waitSec <= 0 {
			waitSec = int(math.Min(1800, 60*math.Pow(2, float64(consec429-1))))
		}
		if waitSec > 3600 {
			waitSec = 3600
		}
		backoff = now + int64(waitSec)
		// Preserve last known subscription_status on transient 429 so active accounts don't vanish!
	case errors.Is(err, ErrAuth):
		status = SubAuthError
		consec429 = 0
		backoff = now + 30*60 // avoid hammering rejected credentials
	default:
		if status == SubUnknown {
			status = SubError
		}
		consec429 = 0
		backoff = now + 120
	}

	_, _ = s.DB.ExecContext(ctx, `UPDATE ai_quota_accounts
		SET subscription_status=?, last_checked_at=?, last_error=?, backoff_until=?, consecutive_429=?
		WHERE id=?`,
		status, now, msg, backoff, consec429, r.ID)
	s.broadcast(r.ID)
	return s.Get(ctx, r.ID)
}

func (s *Service) evaluateAlerts(ctx context.Context, r accountRow, snap Snapshot, primaryPct float64, lastAlertPct int, notif *monitor.Notifier) int {
	// 1. Threshold alert (e.g. >= 85% or 100%).
	if r.AlertThreshold > 0 {
		peak := primaryPct
		for _, w := range snap.Windows {
			if (w.Kind == KindSession5h || w.Kind == KindWeekly) && w.UsedPercent > peak {
				peak = w.UsedPercent
			}
		}
		if peak >= float64(r.AlertThreshold) && lastAlertPct < r.AlertThreshold {
			sev := "warning"
			if peak >= 98 {
				sev = "danger"
			}
			notif.Notify(ctx, "aiquota.limit."+r.ID, sev,
				fmt.Sprintf("%s reached %.0f%%", r.Label, peak),
				fmt.Sprintf("%s subscription quota is at %.0f%%.", titleWords(r.Provider), peak),
				"/ai-quotas")
			lastAlertPct = int(peak)
		}
	}
	// 2. Reset alert: 5h window dropped from >= 50% down to <= 5%.
	if r.AlertOnReset != 0 && r.LastPrimaryPct >= 50 && primaryPct >= 0 && primaryPct <= 5 {
		notif.Notify(ctx, "aiquota.reset."+r.ID, "info",
			fmt.Sprintf("%s quota reset", r.Label),
			"Your 5-hour quota window has reset and is ready to use again.",
			"/ai-quotas")
	}
	return lastAlertPct
}

// RefreshAll refreshes all non-paused accounts with bounded concurrency.
func (s *Service) RefreshAll(ctx context.Context, force bool, notif *monitor.Notifier) ([]AccountView, error) {
	items, err := s.List(ctx)
	if err != nil {
		return nil, err
	}
	sem := make(chan struct{}, 3)
	var wg sync.WaitGroup
	for _, item := range items {
		if item.Visibility == VisibilityPaused {
			continue
		}
		wg.Add(1)
		go func(id string) {
			defer wg.Done()
			sem <- struct{}{}
			defer func() { <-sem }()
			_, _ = s.RefreshAccount(ctx, id, force, notif)
		}(item.ID)
	}
	wg.Wait()
	return s.List(ctx)
}

// History returns recorded primary & weekly utilization samples for the past N hours (max 168h / 7d).
func (s *Service) History(ctx context.Context, id string, hours int) ([]HistoryPoint, error) {
	if hours <= 0 {
		hours = 24
	}
	if hours > 168 {
		hours = 168
	}
	if _, err := s.loadRow(ctx, id); err != nil {
		return nil, err
	}
	since := s.Now().Add(-time.Duration(hours) * time.Hour).Unix()
	rows, err := s.DB.QueryContext(ctx, `SELECT at, primary_pct, weekly_pct FROM ai_quota_history WHERE account_id = ? AND at >= ? ORDER BY at ASC`, id, since)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := make([]HistoryPoint, 0)
	for rows.Next() {
		var p HistoryPoint
		if err := rows.Scan(&p.At, &p.PrimaryPct, &p.WeeklyPct); err != nil {
			return nil, err
		}
		out = append(out, p)
	}
	return out, rows.Err()
}

func (s *Service) recordHistory(ctx context.Context, id string, snap Snapshot, now int64) {
	primary, weekly := extractPrimaryAndWeekly(snap)
	if primary < 0 && weekly < 0 {
		return
	}
	// Deduplicate unchanged points within 25 minutes to keep SQLite tiny.
	var lastAt int64
	var lastP, lastW float64
	err := s.DB.QueryRowContext(ctx, `SELECT at, primary_pct, weekly_pct FROM ai_quota_history WHERE account_id = ? ORDER BY at DESC LIMIT 1`, id).Scan(&lastAt, &lastP, &lastW)
	if err == nil && now-lastAt < 25*60 && math.Abs(lastP-primary) < 0.5 && math.Abs(lastW-weekly) < 0.5 {
		return
	}
	_, _ = s.DB.ExecContext(ctx, `INSERT INTO ai_quota_history(account_id, at, primary_pct, weekly_pct) VALUES(?,?,?,?)`, id, now, primary, weekly)
}

func extractPrimaryAndWeekly(snap Snapshot) (primary, weekly float64) {
	primary, weekly = -1, -1
	for _, w := range snap.Windows {
		if w.Kind == KindSession5h && (primary < 0 || w.UsedPercent > primary) {
			primary = w.UsedPercent
		}
		if w.Kind == KindWeekly && (weekly < 0 || w.UsedPercent > weekly) {
			weekly = w.UsedPercent
		}
	}
	if primary < 0 && len(snap.Windows) > 0 {
		primary = snap.Windows[0].UsedPercent
	}
	return primary, weekly
}

// Run polls configured accounts adaptively until ctx is cancelled and prunes history older than 7 days.
func (s *Service) Run(ctx context.Context, notif *monitor.Notifier) {
	every := s.PollEvery
	if every <= 0 {
		every = activePollEvery
	}
	t := time.NewTicker(every)
	defer t.Stop()
	prune := time.NewTicker(12 * time.Hour)
	defer prune.Stop()

	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			s.PollDue(ctx, notif)
		case <-prune.C:
			cutoff := s.Now().Add(-historyRetention).Unix()
			_, _ = s.DB.ExecContext(ctx, `DELETE FROM ai_quota_history WHERE at < ?`, cutoff)
		}
	}
}

// PollDue refreshes accounts whose adaptive schedule is due and sends optional renewal reminders.
func (s *Service) PollDue(ctx context.Context, notif *monitor.Notifier) {
	rows, err := s.DB.QueryContext(ctx, `SELECT `+selectAccountCols+` FROM ai_quota_accounts ORDER BY position ASC`)
	if err != nil {
		return
	}
	var all []accountRow
	for rows.Next() {
		if r, err := scanAccount(rows.Scan); err == nil {
			all = append(all, r)
		}
	}
	_ = rows.Close()

	now := s.Now().Unix()
	every := s.PollEvery
	if every <= 0 {
		every = activePollEvery
	}
	for _, r := range all {
		if r.Visibility == VisibilityPaused {
			continue
		}
		// Renewal reminder H-2 (within 48h, at most once per 24h).
		if notif != nil && r.RenewsAt > now && r.RenewsAt-now <= 48*3600 && now-r.LastRenewNotified >= 24*3600 {
			notif.Notify(ctx, "aiquota.renew."+r.ID, "info",
				fmt.Sprintf("%s renews soon", r.Label),
				fmt.Sprintf("Subscription renewal date is %s.", time.Unix(r.RenewsAt, 0).UTC().Format("2006-01-02")),
				"/ai-quotas")
			_, _ = s.DB.ExecContext(ctx, `UPDATE ai_quota_accounts SET last_renew_notified=? WHERE id=?`, now, r.ID)
		}
		if r.BackoffUntil > now {
			continue
		}
		wait := int64(every.Seconds())
		if r.SubscriptionStatus == SubUnsubscribed && r.Visibility == VisibilityAuto {
			wait = int64(inactivePollWait.Seconds())
		}
		if r.LastCheckedAt > 0 && now-r.LastCheckedAt < wait {
			continue
		}
		_, _ = s.RefreshAccount(ctx, r.ID, false, notif)
	}
}

func (s *Service) broadcast(accountID string) {
	if s.Hub == nil {
		return
	}
	b, _ := json.Marshal(map[string]any{"accountId": accountID, "at": s.Now().Unix()})
	s.Hub.Publish("aiquota", b)
}

func safeErrMessage(err error) string {
	if err == nil {
		return ""
	}
	var rle *RateLimitError
	var authErr *AuthError
	switch {
	case errors.As(err, &rle):
		if rle.RetryAfter > 0 {
			return fmt.Sprintf("Rate limited (retry in %ds)", rle.RetryAfter)
		}
		return "Rate limited by provider (HTTP 429)"
	case errors.As(err, &authErr):
		return authErr.Error()
	case errors.Is(err, ErrAuth):
		return "Credentials expired or rejected: please reconnect"
	case errors.Is(err, ErrOAuthState):
		return "OAuth session expired: please start login again"
	case errors.Is(err, ErrUpstream):
		return "Provider API temporarily unreachable"
	default:
		return "Failed to fetch quota"
	}
}

func b2i(b bool) int {
	if b {
		return 1
	}
	return 0
}
