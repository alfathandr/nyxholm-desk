// Package exnessacct is the gateway-side registry of Exness trading accounts. API key and secret are sealed
// with the server KEK and only leave the gateway through the token-protected internal endpoint used by the engine.
package exnessacct

import (
	"context"
	"database/sql"
	"errors"
	"net/url"
	"regexp"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgconn"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

// Errors.
var (
	ErrNotFound   = errors.New("exnessacct: account not found")
	ErrValidation = errors.New("exnessacct: invalid input")
	ErrDisabled   = errors.New("exnessacct: account is disabled")
	// ErrTaken: the account number is already registered, by this user or another one.
	ErrTaken = errors.New("exnessacct: account number is already registered")
)

// Allowed enum values.
var (
	platforms = map[string]bool{"exness_api": true, "mt5": true, "mt4": true, "exness_terminal": true}
	modes     = map[string]bool{"real": true, "demo": true}
	types     = map[string]bool{"auto": true, "standard_cent": true, "standard": true, "pro": true, "raw_spread": true, "zero": true}
)

// Service stores accounts. Every method works on the accounts of the owner in its context (package owner), so an
// id of somebody else is ErrNotFound.
type Service struct {
	DB                    *sql.DB
	Env                   *crypto.Envelope
	Now                   func() time.Time
	RestrictDiscoveryHost bool // when true (prod), discoveryBaseUrl must be an official Exness https host
}

// New returns a Service.
func New(db *sql.DB, env *crypto.Envelope) *Service {
	return &Service{DB: db, Env: env, Now: time.Now}
}

func aad(id string) []byte { return []byte("exness:" + id) }

// Account is the public view: it never contains secrets.
type Account struct {
	ID                  string `json:"id"`
	Alias               string `json:"alias"`
	Platform            string `json:"platform"`
	AccountID           string `json:"-"`
	AccountIDMasked     string `json:"accountIdMasked"`
	ServerLabel         string `json:"serverLabel"`
	Mode                string `json:"mode"`
	AccountType         string `json:"accountType"`
	DetectedAccountType string `json:"detectedAccountType"`
	Currency            string `json:"currency"`
	Leverage            int    `json:"leverage"`
	DiscoveryBaseURL    string `json:"discoveryBaseUrl"`
	Enabled             bool   `json:"enabled"`
	IsActive            bool   `json:"isActive"`
	HasSecrets          bool   `json:"hasSecrets"`
	LastTestAt          int64  `json:"lastTestAt"`
	LastTestStatus      string `json:"lastTestStatus"`
	LastTestMessage     string `json:"lastTestMessage"`
	SpecSyncedAt        int64  `json:"specSyncedAt"`
	CreatedAt           int64  `json:"createdAt"`
	UpdatedAt           int64  `json:"updatedAt"`
}

// Credentials are the decrypted values handed to the engine only.
type Credentials struct {
	ID               string `json:"id"`
	Alias            string `json:"alias"`
	AccountID        string `json:"accountId"`
	APIKey           string `json:"apiKey"`
	APISecret        string `json:"apiSecret"`
	DiscoveryBaseURL string `json:"discoveryBaseUrl"`
	AccountType      string `json:"accountType"`
	Mode             string `json:"mode"`
	// Currency is the registry's account currency (tested or entered), so the engine can ignore a rate that
	// does not match the broker's real currency.
	Currency string `json:"currency,omitempty"`
	// AccountUnitsPerUsd is filled by the gateway from the FX cache for non-USD accounts; empty when unknown.
	AccountUnitsPerUsd string `json:"accountUnitsPerUsd,omitempty"`
}

// Input is a create or update request. On update, empty APIKey/APISecret keep the stored value.
type Input struct {
	Alias            string `json:"alias"`
	Platform         string `json:"platform"`
	AccountID        string `json:"accountId"`
	ServerLabel      string `json:"serverLabel"`
	Mode             string `json:"mode"`
	AccountType      string `json:"accountType"`
	Currency         string `json:"currency"`
	Leverage         int    `json:"leverage"`
	APIKey           string `json:"apiKey"`
	APISecret        string `json:"apiSecret"`
	DiscoveryBaseURL string `json:"discoveryBaseUrl"`
	Enabled          *bool  `json:"enabled"`
}

// TestResult is what a connection test stores.
type TestResult struct {
	OK                  bool
	Message             string
	Currency            string
	Leverage            int
	DetectedAccountType string
	SpecsSynced         bool
}

// MaskAccountID returns e.g. "••••4821".
func MaskAccountID(id string) string {
	r := []rune(id)
	if len(r) == 0 {
		return ""
	}
	if len(r) > 4 {
		r = r[len(r)-4:]
	}
	return "••••" + string(r)
}

// NormalizeAccountID strips spaces and dashes and requires digits only.
func NormalizeAccountID(s string) (string, error) {
	var b strings.Builder
	for _, c := range s {
		switch {
		case unicode.IsSpace(c), c == '-', c == 0x2013, c == 0x2014:
		case c >= '0' && c <= '9':
			b.WriteRune(c)
		default:
			return "", errors.New("account id must contain digits only")
		}
	}
	if b.Len() < 3 || b.Len() > 20 {
		return "", errors.New("account id must be 3 to 20 digits")
	}
	return b.String(), nil
}

// CleanSecret strips every whitespace character (pasted keys often carry newlines or spaces).
func CleanSecret(s string) string {
	if m := pemKey.FindStringSubmatch(strings.TrimSpace(s)); m != nil {
		// A one-line form field drops the line breaks that a PEM key needs, so they are put back.
		return "-----BEGIN " + m[1] + "-----\n" + stripSpace(m[2]) + "\n-----END " + m[3] + "-----"
	}
	return stripSpace(s)
}

var pemKey = regexp.MustCompile(`(?s)^-----BEGIN ([A-Z0-9 ]+)-----(.*)-----END ([A-Z0-9 ]+)-----$`)

func stripSpace(s string) string {
	return strings.Map(func(r rune) rune {
		if unicode.IsSpace(r) || r == 0x200b || r == 0xfeff {
			return -1
		}
		return r
	}, s)
}

func verr(msg string) error { return errors.Join(ErrValidation, errors.New(msg)) }

func validate(in *Input, creating, restrictDiscovery bool) error {
	in.Alias = strings.TrimSpace(in.Alias)
	if n := utf8.RuneCountInString(in.Alias); n < 1 || n > 60 {
		return verr("alias must be 1 to 60 characters")
	}
	if in.Platform == "" {
		in.Platform = "exness_api"
	}
	if !platforms[in.Platform] {
		return verr("unknown platform")
	}
	id, err := NormalizeAccountID(in.AccountID)
	if err != nil {
		return verr(err.Error())
	}
	in.AccountID = id
	if in.Mode == "" {
		in.Mode = "real"
	}
	if !modes[in.Mode] {
		return verr("mode must be real or demo")
	}
	if in.AccountType == "" {
		in.AccountType = "auto"
	}
	if !types[in.AccountType] {
		return verr("unknown account type")
	}
	in.ServerLabel = strings.TrimSpace(in.ServerLabel)
	if utf8.RuneCountInString(in.ServerLabel) > 60 {
		return verr("server label too long")
	}
	in.Currency = strings.ToUpper(strings.TrimSpace(in.Currency))
	if len(in.Currency) > 8 || in.Leverage < 0 || in.Leverage > 1000000 {
		return verr("invalid currency or leverage")
	}
	in.APIKey, in.APISecret = CleanSecret(in.APIKey), CleanSecret(in.APISecret)
	if creating && (in.APIKey == "" || in.APISecret == "") {
		return verr("api key and api secret are required")
	}
	if len(in.APIKey) > 2048 || len(in.APISecret) > 8192 {
		return verr("api key or secret too long")
	}
	in.DiscoveryBaseURL = strings.TrimSpace(in.DiscoveryBaseURL)
	if in.DiscoveryBaseURL != "" {
		u, err := url.Parse(in.DiscoveryBaseURL)
		if err != nil || u.Host == "" || u.User != nil || (u.Scheme != "https" && u.Scheme != "http") {
			return verr("discovery base url must be an http(s) url")
		}
		if restrictDiscovery {
			host := strings.ToLower(strings.TrimSuffix(u.Hostname(), "."))
			port := u.Port()
			allowedHost := host == "exness.com" || strings.HasSuffix(host, ".exness.com") ||
				host == "exness-api.com" || strings.HasSuffix(host, ".exness-api.com")
			if u.Scheme != "https" || !allowedHost || (port != "" && port != "443") {
				return verr("discovery base url must use https on an official Exness domain")
			}
		}
	}
	return nil
}

// accountUUID is the same for the same user and account number. The engine files the history under this id, so an
// account that is deleted and added again gets its history back.
func accountUUID(userID, number string) string {
	return uuid.NewSHA1(uuid.NameSpaceOID, []byte("exness:"+userID+":"+number)).String()
}

// taken turns a violation of the unique account number into ErrTaken.
func taken(err error) error {
	var pg *pgconn.PgError
	if errors.As(err, &pg) && (pg.ConstraintName == "exness_accounts_number" || pg.ConstraintName == "exness_accounts_pkey") {
		return ErrTaken
	}
	return err
}

const cols = `id, alias, platform, account_id, server_label, mode, account_type, detected_account_type, currency, leverage,
 discovery_base_url, enabled, is_active, last_test_at, last_test_status, last_test_message, spec_synced_at, created_at, updated_at`

type scanner interface{ Scan(...any) error }

func scan(r scanner) (Account, error) {
	var a Account
	var en, act int
	err := r.Scan(&a.ID, &a.Alias, &a.Platform, &a.AccountID, &a.ServerLabel, &a.Mode, &a.AccountType, &a.DetectedAccountType, &a.Currency, &a.Leverage,
		&a.DiscoveryBaseURL, &en, &act, &a.LastTestAt, &a.LastTestStatus, &a.LastTestMessage, &a.SpecSyncedAt, &a.CreatedAt, &a.UpdatedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return a, ErrNotFound
	}
	a.Enabled, a.IsActive, a.HasSecrets = en == 1, act == 1, true
	a.AccountIDMasked = MaskAccountID(a.AccountID)
	return a, err
}

// Create stores a new account (never active; call SetActive).
func (s *Service) Create(ctx context.Context, in Input) (Account, error) {
	if err := validate(&in, true, s.RestrictDiscoveryHost); err != nil {
		return Account{}, err
	}
	id := accountUUID(owner.From(ctx), in.AccountID)
	k, err := s.Env.Seal([]byte(in.APIKey), aad(id))
	if err != nil {
		return Account{}, err
	}
	sec, err := s.Env.Seal([]byte(in.APISecret), aad(id))
	if err != nil {
		return Account{}, err
	}
	enabled := 1
	if in.Enabled != nil && !*in.Enabled {
		enabled = 0
	}
	now := s.Now().Unix()
	_, err = s.DB.ExecContext(ctx, `INSERT INTO exness_accounts (id, alias, platform, account_id, server_label, mode, account_type, currency, leverage,
 sealed_api_key, sealed_api_secret, discovery_base_url, enabled, created_at, updated_at, user_id) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16)`,
		id, in.Alias, in.Platform, in.AccountID, in.ServerLabel, in.Mode, in.AccountType, in.Currency, in.Leverage, k, sec, in.DiscoveryBaseURL, enabled, now, now, owner.From(ctx))
	if err != nil {
		return Account{}, taken(err)
	}
	return s.Get(ctx, id)
}

// Update changes an account. Empty APIKey, APISecret or AccountID keep the stored value.
func (s *Service) Update(ctx context.Context, id string, in Input) (Account, error) {
	uid := owner.From(ctx)
	tx, err := store.BeginWrite(ctx, s.DB)
	if err != nil {
		return Account{}, err
	}
	defer func() { _ = tx.Rollback() }()
	cur, err := scan(tx.QueryRowContext(ctx, `SELECT `+cols+` FROM exness_accounts WHERE id=$1 AND user_id=$2`, id, uid))
	if err != nil {
		return Account{}, err
	}
	if strings.TrimSpace(in.AccountID) == "" {
		in.AccountID = cur.AccountID
	}
	if err := validate(&in, false, s.RestrictDiscoveryHost); err != nil {
		return Account{}, err
	}
	if in.AccountID != cur.AccountID {
		return Account{}, verr("the account number cannot change; add the other account instead")
	}
	enabled := cur.Enabled
	if in.Enabled != nil {
		enabled = *in.Enabled
	}
	en := 0
	if enabled {
		en = 1
	}
	if _, err := tx.ExecContext(ctx, `UPDATE exness_accounts SET alias=$1, platform=$2, account_id=$3, server_label=$4, mode=$5, account_type=$6,
 currency=CASE WHEN $7<>'' THEN $8 ELSE currency END, leverage=CASE WHEN $9>0 THEN $10 ELSE leverage END, discovery_base_url=$11, enabled=$12, updated_at=$13 WHERE id=$14 AND user_id=$15`,
		in.Alias, in.Platform, in.AccountID, in.ServerLabel, in.Mode, in.AccountType, in.Currency, in.Currency, in.Leverage, in.Leverage,
		in.DiscoveryBaseURL, en, s.Now().Unix(), id, uid); err != nil {
		return Account{}, taken(err)
	}
	if in.APIKey != "" {
		k, err := s.Env.Seal([]byte(in.APIKey), aad(id))
		if err != nil {
			return Account{}, err
		}
		if _, err := tx.ExecContext(ctx, `UPDATE exness_accounts SET sealed_api_key=$1 WHERE id=$2 AND user_id=$3`, k, id, uid); err != nil {
			return Account{}, err
		}
	}
	if in.APISecret != "" {
		sec, err := s.Env.Seal([]byte(in.APISecret), aad(id))
		if err != nil {
			return Account{}, err
		}
		if _, err := tx.ExecContext(ctx, `UPDATE exness_accounts SET sealed_api_secret=$1 WHERE id=$2 AND user_id=$3`, sec, id, uid); err != nil {
			return Account{}, err
		}
	}
	if !enabled && cur.IsActive {
		if _, err := tx.ExecContext(ctx, `UPDATE exness_accounts SET is_active=0 WHERE id=$1 AND user_id=$2`, id, uid); err != nil {
			return Account{}, err
		}
	}
	if err := tx.Commit(); err != nil {
		return Account{}, err
	}
	return s.Get(ctx, id)
}

// Enable toggles the enabled flag. Disabling the active account deactivates it.
func (s *Service) Enable(ctx context.Context, id string, enabled bool) (Account, error) {
	uid := owner.From(ctx)
	tx, err := store.BeginWrite(ctx, s.DB)
	if err != nil {
		return Account{}, err
	}
	defer func() { _ = tx.Rollback() }()
	en := 0
	if enabled {
		en = 1
	}
	q := `UPDATE exness_accounts SET enabled=$1, updated_at=$2 WHERE id=$3 AND user_id=$4`
	if !enabled {
		q = `UPDATE exness_accounts SET enabled=$1, is_active=0, updated_at=$2 WHERE id=$3 AND user_id=$4`
	}
	res, err := tx.ExecContext(ctx, q, en, s.Now().Unix(), id, uid)
	if err != nil {
		return Account{}, err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return Account{}, ErrNotFound
	}
	if err := tx.Commit(); err != nil {
		return Account{}, err
	}
	return s.Get(ctx, id)
}

// Delete removes an account.
func (s *Service) Delete(ctx context.Context, id string) error {
	res, err := s.DB.ExecContext(ctx, `DELETE FROM exness_accounts WHERE id=$1 AND user_id=$2`, id, owner.From(ctx))
	if err != nil {
		return err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return ErrNotFound
	}
	return nil
}

// Get returns one account.
func (s *Service) Get(ctx context.Context, id string) (Account, error) {
	return scan(s.DB.QueryRowContext(ctx, `SELECT `+cols+` FROM exness_accounts WHERE id=$1 AND user_id=$2`, id, owner.From(ctx)))
}

// Active returns the active account or ErrNotFound.
func (s *Service) Active(ctx context.Context) (Account, error) {
	return scan(s.DB.QueryRowContext(ctx, `SELECT `+cols+` FROM exness_accounts WHERE is_active=1 AND user_id=$1`, owner.From(ctx)))
}

// List returns all accounts, active first.
func (s *Service) List(ctx context.Context) ([]Account, error) {
	rows, err := s.DB.QueryContext(ctx, `SELECT `+cols+` FROM exness_accounts WHERE user_id=$1 ORDER BY is_active DESC, created_at, id`, owner.From(ctx))
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []Account{}
	for rows.Next() {
		a, err := scan(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, a)
	}
	return out, rows.Err()
}

// SetActive makes id the single active account.
func (s *Service) SetActive(ctx context.Context, id string) (Account, error) {
	uid := owner.From(ctx)
	tx, err := store.BeginWrite(ctx, s.DB)
	if err != nil {
		return Account{}, err
	}
	defer func() { _ = tx.Rollback() }()
	a, err := scan(tx.QueryRowContext(ctx, `SELECT `+cols+` FROM exness_accounts WHERE id=$1 AND user_id=$2`, id, uid))
	if err != nil {
		return Account{}, err
	}
	if !a.Enabled {
		return Account{}, ErrDisabled
	}
	if _, err := tx.ExecContext(ctx, `UPDATE exness_accounts SET is_active=0 WHERE is_active=1 AND id<>$1 AND user_id=$2`, id, uid); err != nil {
		return Account{}, err
	}
	res, err := tx.ExecContext(ctx, `UPDATE exness_accounts SET is_active=1, updated_at=$1 WHERE id=$2 AND user_id=$3 AND enabled=1`, s.Now().Unix(), id, uid)
	if err != nil {
		return Account{}, err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return Account{}, ErrDisabled
	}
	if err := tx.Commit(); err != nil {
		return Account{}, err
	}
	return s.Get(ctx, id)
}

// Credentials decrypts the account's secrets. Callers must audit the access and never log the result.
func (s *Service) Credentials(ctx context.Context, id string) (Credentials, error) {
	var c Credentials
	var k, sec []byte
	err := s.DB.QueryRowContext(ctx, `SELECT id, alias, account_id, discovery_base_url, account_type, mode, currency, enabled, sealed_api_key, sealed_api_secret FROM exness_accounts WHERE id=$1 AND user_id=$2`, id, owner.From(ctx)).
		Scan(&c.ID, &c.Alias, &c.AccountID, &c.DiscoveryBaseURL, &c.AccountType, &c.Mode, &c.Currency, new(int), &k, &sec)
	if errors.Is(err, sql.ErrNoRows) {
		return c, ErrNotFound
	}
	if err != nil {
		return c, err
	}
	kb, err := s.Env.Open(k, aad(id))
	if err != nil {
		return Credentials{}, err
	}
	sb, err := s.Env.Open(sec, aad(id))
	if err != nil {
		return Credentials{}, err
	}
	c.APIKey, c.APISecret = string(kb), string(sb)
	return c, nil
}

// ActiveCredentials decrypts the active account's secrets.
func (s *Service) ActiveCredentials(ctx context.Context) (Credentials, error) {
	a, err := s.Active(ctx)
	if err != nil {
		return Credentials{}, err
	}
	return s.Credentials(ctx, a.ID)
}

// RecordTest stores the outcome of a connection test and spec sync.
func (s *Service) RecordTest(ctx context.Context, id string, r TestResult) (Account, error) {
	if _, err := s.Get(ctx, id); err != nil {
		return Account{}, err
	}
	r.Currency = strings.ToUpper(strings.TrimSpace(r.Currency))
	status := "failed"
	if r.OK {
		status = "ok"
	}
	msg := r.Message
	if utf8.RuneCountInString(msg) > 300 {
		msg = string([]rune(msg)[:300])
	}
	now := s.Now().Unix()
	synced := 0
	if r.OK && r.SpecsSynced {
		synced = 1
	}
	if _, err := s.DB.ExecContext(ctx, `UPDATE exness_accounts SET last_test_at=$1, last_test_status=$2, last_test_message=$3,
 currency=CASE WHEN $4<>'' THEN $5 ELSE currency END, leverage=CASE WHEN $6>0 THEN $7 ELSE leverage END,
 detected_account_type=CASE WHEN $8<>'' THEN $9 ELSE detected_account_type END,
 spec_synced_at=CASE WHEN $10=1 THEN $11 ELSE spec_synced_at END, updated_at=$12 WHERE id=$13`,
		now, status, msg, r.Currency, r.Currency, r.Leverage, r.Leverage, r.DetectedAccountType, r.DetectedAccountType, synced, now, now, id); err != nil {
		return Account{}, err
	}
	return s.Get(ctx, id)
}

// Deactivate clears the active flag of id.
func (s *Service) Deactivate(ctx context.Context, id string) error {
	_, err := s.DB.ExecContext(ctx, `UPDATE exness_accounts SET is_active=0, updated_at=$1 WHERE id=$2 AND user_id=$3`, s.Now().Unix(), id, owner.From(ctx))
	return err
}
