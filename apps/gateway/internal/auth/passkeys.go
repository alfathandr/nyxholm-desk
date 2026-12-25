package auth

import (
	"context"
	"crypto/rand"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"sync"
	"time"

	"github.com/go-webauthn/webauthn/protocol"
	"github.com/go-webauthn/webauthn/webauthn"
	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

const (
	ceremonyTTL     = 5 * time.Minute
	maxCeremonies   = 64
	userHandleKVKey = "webauthn_user_handle"
)

// Ceremony kinds (a ceremony started for one purpose cannot be finished for another).
const (
	KindRegister = "register"
	KindLogin    = "login"
	KindStepUp   = "stepup"
)

var (
	// ErrCeremony: unknown, expired, or wrong-kind ceremony.
	ErrCeremony = errors.New("auth: ceremony not found or expired")
	// ErrPasskey: verification failed (no detail by design).
	ErrPasskey = errors.New("auth: passkey verification failed")
	// ErrCloneWarning: the authenticator's signature counter went backwards (cloned credential).
	ErrCloneWarning = errors.New("auth: possible cloned authenticator")
	// ErrLastPasskey: refusing to delete the only passkey.
	ErrLastPasskey = errors.New("auth: cannot delete the last passkey")
)

// Passkeys runs WebAuthn ceremonies for the single owner. User verification is always required
// (blueprint §10.2 A07) and credentials are discoverable so login needs no username.
type Passkeys struct {
	wa    *webauthn.WebAuthn
	st    *store.Store
	email string
	now   func() time.Time

	mu         sync.Mutex
	ceremonies map[string]ceremony
}

type ceremony struct {
	kind    string
	session webauthn.SessionData
	label   string
	expires time.Time
}

// NewPasskeys builds the WebAuthn relying party for rpID/origin.
func NewPasskeys(st *store.Store, rpID, origin, ownerEmail string) (*Passkeys, error) {
	wa, err := webauthn.New(&webauthn.Config{
		RPID:          rpID,
		RPDisplayName: "Nyxholm",
		RPOrigins:     []string{origin},
		AuthenticatorSelection: protocol.AuthenticatorSelection{
			ResidentKey:        protocol.ResidentKeyRequirementRequired,
			RequireResidentKey: protocol.ResidentKeyRequired(),
			UserVerification:   protocol.VerificationRequired,
		},
		AttestationPreference: protocol.PreferNoAttestation,
	})
	if err != nil {
		return nil, fmt.Errorf("auth: webauthn config: %w", err)
	}
	return &Passkeys{wa: wa, st: st, email: ownerEmail, now: time.Now, ceremonies: map[string]ceremony{}}, nil
}

type owner struct {
	handle []byte
	email  string
	creds  []webauthn.Credential
}

func (o *owner) WebAuthnID() []byte                         { return o.handle }
func (o *owner) WebAuthnName() string                       { return o.email }
func (o *owner) WebAuthnDisplayName() string                { return o.email }
func (o *owner) WebAuthnCredentials() []webauthn.Credential { return o.creds }

func (p *Passkeys) owner(ctx context.Context) (*owner, error) {
	handle, err := p.st.GetKV(ctx, userHandleKVKey)
	if errors.Is(err, sql.ErrNoRows) {
		handle = make([]byte, 32)
		if _, err := rand.Read(handle); err != nil {
			return nil, err
		}
		if err := p.st.SetKV(ctx, db.SetKVParams{Key: userHandleKVKey, Value: handle, UpdatedAt: p.now().Unix()}); err != nil {
			return nil, err
		}
	} else if err != nil {
		return nil, err
	}
	rows, err := p.st.ListPasskeys(ctx)
	if err != nil {
		return nil, err
	}
	o := &owner{handle: handle, email: p.email}
	for _, r := range rows {
		var c webauthn.Credential
		if err := json.Unmarshal(r.Credential, &c); err != nil {
			return nil, fmt.Errorf("auth: corrupt credential %s", r.ID)
		}
		o.creds = append(o.creds, c)
	}
	return o, nil
}

// Count returns the number of registered passkeys.
func (p *Passkeys) Count(ctx context.Context) (int, error) {
	n, err := p.st.CountPasskeys(ctx)
	return int(n), err
}

func (p *Passkeys) put(c ceremony) (string, error) {
	b := make([]byte, 16)
	if _, err := rand.Read(b); err != nil {
		return "", err
	}
	id := base64.RawURLEncoding.EncodeToString(b)
	p.mu.Lock()
	defer p.mu.Unlock()
	now := p.now()
	for k, v := range p.ceremonies {
		if now.After(v.expires) {
			delete(p.ceremonies, k)
		}
	}
	if len(p.ceremonies) >= maxCeremonies { // bound memory against abuse
		return "", ErrCeremony
	}
	c.expires = now.Add(ceremonyTTL)
	p.ceremonies[id] = c
	return id, nil
}

// take removes and returns a ceremony (single use).
func (p *Passkeys) take(id, kind string) (ceremony, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	c, ok := p.ceremonies[id]
	delete(p.ceremonies, id)
	if !ok || c.kind != kind || p.now().After(c.expires) {
		return ceremony{}, ErrCeremony
	}
	return c, nil
}

// BeginRegistration starts a passkey registration; it returns the options and the ceremony id (cookie).
func (p *Passkeys) BeginRegistration(ctx context.Context, label string) (any, string, error) {
	o, err := p.owner(ctx)
	if err != nil {
		return nil, "", err
	}
	exclude := make([]protocol.CredentialDescriptor, 0, len(o.creds))
	for _, c := range o.creds {
		exclude = append(exclude, c.Descriptor())
	}
	opts, session, err := p.wa.BeginRegistration(o,
		webauthn.WithExclusions(exclude),
		webauthn.WithExtensions(webauthn.WithExtensionPRFSupport()),
	)
	if err != nil {
		return nil, "", err
	}
	id, err := p.put(ceremony{kind: KindRegister, session: *session, label: label})
	return opts, id, err
}

// FinishRegistration verifies the attestation and stores the new passkey. credential is the raw JSON
// from navigator.credentials.create (as produced by @simplewebauthn/browser).
func (p *Passkeys) FinishRegistration(ctx context.Context, ceremonyID string, credential []byte, label string) (id, usedLabel string, err error) {
	c, err := p.take(ceremonyID, KindRegister)
	if err != nil {
		return "", "", err
	}
	o, err := p.owner(ctx)
	if err != nil {
		return "", "", err
	}
	parsed, err := protocol.ParseCredentialCreationResponseBytes(credential)
	if err != nil {
		return "", "", ErrPasskey
	}
	cred, err := p.wa.CreateCredential(o, c.session, parsed)
	if err != nil {
		return "", "", ErrPasskey
	}
	if !cred.Flags.UserVerified {
		return "", "", ErrPasskey // UV is mandatory
	}
	raw, err := json.Marshal(cred)
	if err != nil {
		return "", "", err
	}
	if label == "" {
		label = c.label
	}
	if label == "" {
		label = "Passkey"
	}
	id = uuid.NewString()
	prf := int64(0)
	if prfEnabled(credential) {
		prf = 1
	}
	if err := p.st.CreatePasskey(ctx, db.CreatePasskeyParams{
		ID: id, CredentialID: cred.ID, Credential: raw, Label: label, Prf: prf, CreatedAt: p.now().Unix(),
	}); err != nil {
		return "", "", err
	}
	return id, label, nil
}

// prfEnabled reads clientExtensionResults.prf.enabled from the raw registration JSON.
func prfEnabled(credential []byte) bool {
	var v struct {
		Ext struct {
			PRF struct {
				Enabled bool `json:"enabled"`
			} `json:"prf"`
		} `json:"clientExtensionResults"`
	}
	return json.Unmarshal(credential, &v) == nil && v.Ext.PRF.Enabled
}

// BeginAssertion starts a login (kind=login) or a step-up (kind=stepup). The registered credential ids are
// sent as allowCredentials without transport restrictions: stale passkeys left over from a previous installation
// are never presented, while synced passkeys and browser extensions (e.g. Firefox/Zen on Linux) are not skipped
// when a credential was originally registered over hybrid/QR transport.
func (p *Passkeys) BeginAssertion(ctx context.Context, kind string) (any, string, error) {
	if kind != KindLogin && kind != KindStepUp {
		return nil, "", ErrCeremony
	}
	o, err := p.owner(ctx)
	if err != nil {
		return nil, "", err
	}
	if len(o.creds) == 0 {
		return nil, "", ErrPasskey
	}
	allowed := make([]protocol.CredentialDescriptor, 0, len(o.creds))
	for _, c := range o.creds {
		d := c.Descriptor()
		d.Transport = nil
		allowed = append(allowed, d)
	}
	opts, session, err := p.wa.BeginLogin(
		o,
		webauthn.WithAllowedCredentials(allowed),
		webauthn.WithUserVerification(protocol.VerificationRequired),
	)
	if err != nil {
		return nil, "", err
	}
	id, err := p.put(ceremony{kind: kind, session: *session})
	return opts, id, err
}

// FinishAssertion verifies an assertion and returns the passkey id used. The signature counter is
// persisted, and a decreasing counter is rejected as a cloned authenticator.
func (p *Passkeys) FinishAssertion(ctx context.Context, kind, ceremonyID string, credential []byte) (string, error) {
	c, err := p.take(ceremonyID, kind)
	if err != nil {
		return "", err
	}
	o, err := p.owner(ctx)
	if err != nil {
		return "", err
	}
	parsed, err := protocol.ParseCredentialRequestResponseBytes(credential)
	if err != nil {
		return "", ErrPasskey
	}
	cred, err := p.wa.ValidateLogin(o, c.session, parsed)
	if err != nil {
		return "", ErrPasskey
	}
	if cred.Authenticator.CloneWarning {
		return "", ErrCloneWarning
	}
	row, err := p.st.GetPasskeyByCredentialID(ctx, cred.ID)
	if err != nil {
		return "", ErrPasskey
	}
	raw, err := json.Marshal(cred)
	if err != nil {
		return "", err
	}
	if err := p.st.UpdatePasskeyCredential(ctx, db.UpdatePasskeyCredentialParams{
		Credential: raw, LastUsedAt: sql.NullInt64{Int64: p.now().Unix(), Valid: true}, ID: row.ID,
	}); err != nil {
		return "", err
	}
	return row.ID, nil
}

// Delete removes a passkey; the last one cannot be removed.
func (p *Passkeys) Delete(ctx context.Context, id string) (bool, error) {
	n, err := p.st.CountPasskeys(ctx)
	if err != nil {
		return false, err
	}
	if n <= 1 {
		if _, err := p.st.GetPasskey(ctx, id); err == nil {
			return false, ErrLastPasskey
		}
		return false, nil
	}
	rows, err := p.st.DeletePasskey(ctx, id)
	return rows > 0, err
}
