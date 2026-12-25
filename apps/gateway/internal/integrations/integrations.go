// Package integrations stores third-party credentials (Google refresh token now; Cloudflare, Midtrans,
// OpenWA, GitHub and AI keys in later phases). Each secret is sealed with the server KEK
// (envelope encryption, AAD bound to the record id) and a second copy is sealed to the owner's HPKE
// escrow key so it can travel inside the vault bundle (ADR-0005).
package integrations

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"strings"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/escrow"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

// Providers.
const (
	ProviderGoogle = "google"
	// ProviderGmail is one Mail account (any Google account; one row per account).
	ProviderGmail = "gmail"
	// ProviderOutlook is one Microsoft Outlook / Microsoft 365 Mail account.
	ProviderOutlook = "outlook"
)

// Statuses.
const (
	StatusOK      = "ok"
	StatusExpired = "expired"
	StatusRevoked = "revoked"
	StatusError   = "error"
)

const escrowKeyKV = "escrow_public_key"

// ErrNotFound is returned when an integration does not exist.
var ErrNotFound = errors.New("integrations: not found")

// Record is an integration without its secret.
type Record struct {
	ID        string
	Provider  string
	Label     string
	Account   string
	Scopes    []string
	Status    string
	CheckedAt *time.Time
	CreatedAt time.Time
}

// Plain is what is sealed into the escrow blob (and restored from it).
type Plain struct {
	Provider string          `json:"provider"`
	Label    string          `json:"label"`
	Account  string          `json:"account"`
	Scopes   []string        `json:"scopes"`
	Secret   json.RawMessage `json:"secret"`
}

// Service manages integration records.
type Service struct {
	st  *store.Store
	env *crypto.Envelope
	now func() time.Time
}

// New returns a Service.
func New(st *store.Store, env *crypto.Envelope) *Service {
	return &Service{st: st, env: env, now: time.Now}
}

func aad(id string) []byte { return []byte("integration:" + id) }

func toRecord(r db.Integration) Record {
	rec := Record{ID: r.ID, Provider: r.Provider, Label: r.Label, Account: r.Account, Status: r.Status, CreatedAt: time.Unix(r.CreatedAt, 0).UTC()}
	if r.Scopes != "" {
		rec.Scopes = strings.Split(r.Scopes, " ")
	}
	if r.CheckedAt.Valid {
		t := time.Unix(r.CheckedAt.Int64, 0).UTC()
		rec.CheckedAt = &t
	}
	return rec
}

// Upsert creates or replaces the single integration of provider+account and returns its id.
// secret is any JSON value (e.g. an oauth2 token); it is never logged.
func (s *Service) Upsert(ctx context.Context, provider, label, account string, scopes []string, secret json.RawMessage) (string, error) {
	existing, err := s.find(ctx, provider, account)
	if err != nil {
		return "", err
	}
	id := uuid.NewString()
	created := s.now().Unix()
	if existing != nil {
		id, created = existing.ID, existing.CreatedAt
	}
	blob, err := s.env.Seal(secret, aad(id))
	if err != nil {
		return "", err
	}
	escrowBlob, err := s.escrowBlob(ctx, id, Plain{Provider: provider, Label: label, Account: account, Scopes: scopes, Secret: secret})
	if err != nil {
		return "", err
	}
	now := sql.NullInt64{Int64: s.now().Unix(), Valid: true}
	if existing != nil {
		if err = s.st.UpdateIntegrationToken(ctx, db.UpdateIntegrationTokenParams{TokenBlob: blob, EscrowBlob: escrowBlob, Status: StatusOK, CheckedAt: now, ID: id}); err != nil {
			return id, err
		}
		// A new consent can widen (or narrow) the granted scopes, e.g. Planner on top of the parent grant.
		_, err = s.st.DB.ExecContext(ctx, `UPDATE integrations SET scopes=? WHERE id=?`, strings.Join(scopes, " "), id)
		return id, err
	}
	err = s.st.CreateIntegration(ctx, db.CreateIntegrationParams{
		ID: id, Provider: provider, Label: label, Account: account, Scopes: strings.Join(scopes, " "), Status: StatusOK,
		TokenBlob: blob, EscrowBlob: escrowBlob, CheckedAt: now, CreatedAt: created,
	})
	return id, err
}

func (s *Service) find(ctx context.Context, provider, account string) (*db.Integration, error) {
	rows, err := s.st.ListIntegrations(ctx)
	if err != nil {
		return nil, err
	}
	for i := range rows {
		if rows[i].Provider == provider && rows[i].Account == account {
			return &rows[i], nil
		}
	}
	return nil, nil
}

// escrowBlob returns the HPKE-sealed copy, or nil if no escrow key is registered yet.
func (s *Service) escrowBlob(ctx context.Context, id string, p Plain) ([]byte, error) {
	pub, err := s.st.GetKV(ctx, escrowKeyKV)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	raw, err := json.Marshal(p)
	if err != nil {
		return nil, err
	}
	return escrow.Seal(pub, escrow.Info(id, p.Provider), raw)
}

// Secret decrypts the stored secret of an integration.
func (s *Service) Secret(ctx context.Context, id string) (json.RawMessage, error) {
	row, err := s.st.GetIntegration(ctx, id)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	return s.env.Open(row.TokenBlob, aad(id))
}

// Get returns a single integration by id (no secret).
func (s *Service) Get(ctx context.Context, id string) (*Record, error) {
	row, err := s.st.GetIntegration(ctx, id)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	rec := toRecord(row)
	return &rec, nil
}

// ByProvider returns the first integration of provider, if any.
func (s *Service) ByProvider(ctx context.Context, provider string) (*Record, error) {
	rows, err := s.st.ListIntegrations(ctx)
	if err != nil {
		return nil, err
	}
	for _, r := range rows {
		if r.Provider == provider {
			rec := toRecord(r)
			return &rec, nil
		}
	}
	return nil, nil
}

// List returns all integrations (no secrets).
func (s *Service) List(ctx context.Context) ([]Record, error) {
	rows, err := s.st.ListIntegrations(ctx)
	if err != nil {
		return nil, err
	}
	out := make([]Record, 0, len(rows))
	for _, r := range rows {
		out = append(out, toRecord(r))
	}
	return out, nil
}

// SetStatus records the result of a token check.
func (s *Service) SetStatus(ctx context.Context, id, status string) error {
	return s.st.UpdateIntegrationStatus(ctx, db.UpdateIntegrationStatusParams{
		Status: status, CheckedAt: sql.NullInt64{Int64: s.now().Unix(), Valid: true}, ID: id,
	})
}

// Delete removes an integration.
func (s *Service) Delete(ctx context.Context, id string) error {
	n, err := s.st.DeleteIntegration(ctx, id)
	if err != nil {
		return err
	}
	if n == 0 {
		return ErrNotFound
	}
	return nil
}

// RegisterEscrowKey stores the owner's X25519 public key and (re)seals every existing integration to it.
func (s *Service) RegisterEscrowKey(ctx context.Context, pubB64 string) error {
	pub, err := escrow.ParsePublicKey(pubB64)
	if err != nil {
		return err
	}
	if err := s.st.SetKV(ctx, db.SetKVParams{Key: escrowKeyKV, Value: pub, UpdatedAt: s.now().Unix()}); err != nil {
		return err
	}
	rows, err := s.st.ListIntegrations(ctx)
	if err != nil {
		return err
	}
	for _, r := range rows {
		secret, err := s.env.Open(r.TokenBlob, aad(r.ID))
		if err != nil {
			return err
		}
		blob, err := s.escrowBlob(ctx, r.ID, Plain{Provider: r.Provider, Label: r.Label, Account: r.Account, Scopes: splitScopes(r.Scopes), Secret: secret})
		if err != nil {
			return err
		}
		if err := s.st.UpdateIntegrationToken(ctx, db.UpdateIntegrationTokenParams{
			TokenBlob: r.TokenBlob, EscrowBlob: blob, Status: r.Status, CheckedAt: r.CheckedAt, ID: r.ID,
		}); err != nil {
			return err
		}
	}
	return nil
}

func splitScopes(s string) []string {
	if s == "" {
		return nil
	}
	return strings.Split(s, " ")
}

// EscrowBlob is a sealed copy for the vault bundle.
type EscrowBlob struct {
	IntegrationID string
	Provider      string
	Blob          []byte
}

// EscrowBlobs returns the HPKE copies the browser must store inside the vault bundle.
func (s *Service) EscrowBlobs(ctx context.Context) ([]EscrowBlob, error) {
	rows, err := s.st.ListIntegrations(ctx)
	if err != nil {
		return nil, err
	}
	var out []EscrowBlob
	for _, r := range rows {
		if len(r.EscrowBlob) > 0 {
			out = append(out, EscrowBlob{IntegrationID: r.ID, Provider: r.Provider, Blob: r.EscrowBlob})
		}
	}
	return out, nil
}

// Restore opens blobs with the escrow private key, re-wraps the secrets under this gateway's KEK and
// recreates the records (restore on a fresh VPS, blueprint §4.4). It returns the number restored.
// The private key and all plaintexts only live in memory for the duration of the call.
func (s *Service) Restore(ctx context.Context, privB64 string, blobs []EscrowBlob) (int, error) {
	priv, err := escrow.ParsePrivateKey(privB64)
	if err != nil {
		return 0, err
	}
	defer crypto.Zero(priv)
	restored := 0
	for _, b := range blobs {
		raw, err := escrow.Open(priv, escrow.Info(b.IntegrationID, b.Provider), b.Blob)
		if err != nil {
			return restored, err
		}
		var p Plain
		if err := json.Unmarshal(raw, &p); err != nil || p.Provider != b.Provider {
			crypto.Zero(raw)
			return restored, escrow.ErrOpen
		}
		crypto.Zero(raw)
		if err := s.restoreOne(ctx, b, p); err != nil {
			return restored, err
		}
		restored++
	}
	return restored, nil
}

func (s *Service) restoreOne(ctx context.Context, b EscrowBlob, p Plain) error {
	// A fresh gateway may already have re-linked the same account under a new id (e.g. onboarding after a
	// server loss). The restored id is the one the vault knows, so replace the newcomer instead of duplicating.
	if dup, err := s.find(ctx, p.Provider, p.Account); err != nil {
		return err
	} else if dup != nil && dup.ID != b.IntegrationID {
		if _, err := s.st.DeleteIntegration(ctx, dup.ID); err != nil {
			return err
		}
	}
	sealed, err := s.env.Seal(p.Secret, aad(b.IntegrationID))
	if err != nil {
		return err
	}
	now := s.now().Unix()
	if _, err := s.st.GetIntegration(ctx, b.IntegrationID); err == nil {
		return s.st.UpdateIntegrationToken(ctx, db.UpdateIntegrationTokenParams{
			TokenBlob: sealed, EscrowBlob: b.Blob, Status: StatusOK, CheckedAt: sql.NullInt64{Int64: now, Valid: true}, ID: b.IntegrationID,
		})
	}
	return s.st.CreateIntegration(ctx, db.CreateIntegrationParams{
		ID: b.IntegrationID, Provider: p.Provider, Label: p.Label, Account: p.Account, Scopes: strings.Join(p.Scopes, " "),
		Status: StatusOK, TokenBlob: sealed, EscrowBlob: b.Blob, CheckedAt: sql.NullInt64{Int64: now, Valid: true}, CreatedAt: now,
	})
}

// Registered reports whether an escrow public key is on file (false on a fresh gateway).
func (s *Service) Registered(ctx context.Context) bool {
	_, err := s.st.GetKV(ctx, escrowKeyKV)
	return err == nil
}
