package integrations

import (
	"bytes"
	"context"
	"crypto/ecdh"
	"crypto/rand"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/escrow"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

func newSvc(t *testing.T, kekByte byte) (*Service, *store.Store) {
	t.Helper()
	st, err := store.Open(context.Background(), t.TempDir()+"/i.db")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	env, _ := crypto.NewEnvelope(bytes.Repeat([]byte{kekByte}, 32))
	return New(st, env), st
}

func b64(b []byte) string { return base64.RawURLEncoding.EncodeToString(b) }

func TestUpsertStoresSecretEncryptedAndIsReadable(t *testing.T) {
	ctx := context.Background()
	s, st := newSvc(t, 1)
	secret := json.RawMessage(`{"refresh_token":"1//super-secret"}`)
	id, err := s.Upsert(ctx, ProviderGoogle, "alfathandr@gmail.com", "alfathandr@gmail.com", []string{"openid", "email"}, secret)
	if err != nil {
		t.Fatal(err)
	}
	row, _ := st.GetIntegration(ctx, id)
	if bytes.Contains(row.TokenBlob, []byte("super-secret")) {
		t.Fatal("token must be stored encrypted")
	}
	got, err := s.Secret(ctx, id)
	if err != nil || string(got) != string(secret) {
		t.Fatalf("secret: %s %v", got, err)
	}
	// Upsert of the same account replaces, not duplicates, and keeps the id.
	id2, _ := s.Upsert(ctx, ProviderGoogle, "x", "alfathandr@gmail.com", nil, json.RawMessage(`{"refresh_token":"new"}`))
	if id2 != id {
		t.Fatal("same provider+account must keep its id")
	}
	list, _ := s.List(ctx)
	if len(list) != 1 || list[0].Status != StatusOK || list[0].Provider != ProviderGoogle {
		t.Fatalf("list: %+v", list)
	}
	if got, _ := s.Secret(ctx, id); !strings.Contains(string(got), "new") {
		t.Fatal("secret must be replaced")
	}
}

func TestSecretIsBoundToItsRecord(t *testing.T) {
	ctx := context.Background()
	s, st := newSvc(t, 1)
	a, _ := s.Upsert(ctx, "google", "a", "a@x", nil, json.RawMessage(`"A"`))
	b, _ := s.Upsert(ctx, "google", "b", "b@x", nil, json.RawMessage(`"B"`))
	rowA, _ := st.GetIntegration(ctx, a)
	// Swap A's ciphertext into B's row: the AAD (record id) must make it unreadable.
	_ = st.UpdateIntegrationToken(ctx, dbUpdate(b, rowA.TokenBlob))
	if _, err := s.Secret(ctx, b); err == nil {
		t.Fatal("a blob moved to another record must not decrypt")
	}
	if _, err := s.Secret(ctx, "missing"); !errors.Is(err, ErrNotFound) {
		t.Fatal("missing id")
	}
}

func TestEscrowKeyRegistrationSealsExistingAndFutureIntegrations(t *testing.T) {
	ctx := context.Background()
	s, _ := newSvc(t, 1)
	id1, _ := s.Upsert(ctx, "google", "a", "a@x", []string{"drive.appdata"}, json.RawMessage(`{"refresh_token":"R1"}`))
	if blobs, _ := s.EscrowBlobs(ctx); len(blobs) != 0 {
		t.Fatal("no escrow key yet: no blobs")
	}
	k, _ := ecdh.X25519().GenerateKey(rand.Reader)
	if err := s.RegisterEscrowKey(ctx, b64(k.PublicKey().Bytes())); err != nil {
		t.Fatal(err)
	}
	id2, _ := s.Upsert(ctx, "cloudflare", "cf", "acct", nil, json.RawMessage(`{"token":"R2"}`)) // after registration
	blobs, _ := s.EscrowBlobs(ctx)
	if len(blobs) != 2 {
		t.Fatalf("both integrations must have a blob, got %d", len(blobs))
	}
	for _, b := range blobs {
		if bytes.Contains(b.Blob, []byte("R1")) || bytes.Contains(b.Blob, []byte("R2")) {
			t.Fatal("blob must be encrypted")
		}
		pt, err := escrow.Open(k.Bytes(), escrow.Info(b.IntegrationID, b.Provider), b.Blob)
		if err != nil {
			t.Fatalf("blob %s must open with the escrow private key: %v", b.IntegrationID, err)
		}
		if b.IntegrationID != id1 && b.IntegrationID != id2 || !strings.Contains(string(pt), `"secret"`) {
			t.Fatal("unexpected blob content")
		}
	}
	if err := s.RegisterEscrowKey(ctx, "not-a-key"); err == nil {
		t.Fatal("invalid key must be rejected")
	}
}

func TestRestoreOnAFreshGatewayWithADifferentKEK(t *testing.T) {
	ctx := context.Background()
	old, _ := newSvc(t, 1)
	k, _ := ecdh.X25519().GenerateKey(rand.Reader)
	_ = old.RegisterEscrowKey(ctx, b64(k.PublicKey().Bytes()))
	id, _ := old.Upsert(ctx, "google", "alfathandr@gmail.com", "alfathandr@gmail.com", []string{"openid"}, json.RawMessage(`{"refresh_token":"1//keep-me"}`))
	blobs, _ := old.EscrowBlobs(ctx)

	fresh, _ := newSvc(t, 2) // new VPS: empty database and a different KEK
	n, err := fresh.Restore(ctx, b64(k.Bytes()), blobs)
	if err != nil || n != 1 {
		t.Fatalf("restore: n=%d err=%v", n, err)
	}
	got, err := fresh.Secret(ctx, id)
	if err != nil || !strings.Contains(string(got), "1//keep-me") {
		t.Fatalf("secret after restore: %s %v", got, err)
	}
	list, _ := fresh.List(ctx)
	if len(list) != 1 || list[0].Account != "alfathandr@gmail.com" || list[0].Scopes[0] != "openid" {
		t.Fatalf("record metadata must be restored: %+v", list)
	}
	// Restoring twice is idempotent.
	if n, err := fresh.Restore(ctx, b64(k.Bytes()), blobs); err != nil || n != 1 {
		t.Fatalf("idempotent restore: %d %v", n, err)
	}
	if l, _ := fresh.List(ctx); len(l) != 1 {
		t.Fatal("no duplicates")
	}
}

func TestRestoreRejectsWrongKeyBadBlobsAndSwappedContext(t *testing.T) {
	ctx := context.Background()
	old, _ := newSvc(t, 1)
	k, _ := ecdh.X25519().GenerateKey(rand.Reader)
	other, _ := ecdh.X25519().GenerateKey(rand.Reader)
	_ = old.RegisterEscrowKey(ctx, b64(k.PublicKey().Bytes()))
	id, _ := old.Upsert(ctx, "google", "a", "a@x", nil, json.RawMessage(`"S"`))
	blobs, _ := old.EscrowBlobs(ctx)
	fresh, _ := newSvc(t, 2)

	if _, err := fresh.Restore(ctx, b64(other.Bytes()), blobs); err == nil {
		t.Fatal("wrong escrow key must fail")
	}
	if _, err := fresh.Restore(ctx, "bad", blobs); err == nil {
		t.Fatal("malformed key must fail")
	}
	swapped := []EscrowBlob{{IntegrationID: "00000000-0000-4000-8000-000000000000", Provider: "google", Blob: blobs[0].Blob}}
	if _, err := fresh.Restore(ctx, b64(k.Bytes()), swapped); err == nil {
		t.Fatal("blob presented under another integration id must fail")
	}
	wrongProvider := []EscrowBlob{{IntegrationID: id, Provider: "github", Blob: blobs[0].Blob}}
	if _, err := fresh.Restore(ctx, b64(k.Bytes()), wrongProvider); err == nil {
		t.Fatal("blob presented under another provider must fail")
	}
	if l, _ := fresh.List(ctx); len(l) != 0 {
		t.Fatal("failed restores must not create records")
	}
}

func TestStatusDeleteByProvider(t *testing.T) {
	ctx := context.Background()
	s, _ := newSvc(t, 1)
	id, _ := s.Upsert(ctx, "google", "a", "a@x", nil, json.RawMessage(`"S"`))
	if rec, _ := s.ByProvider(ctx, "google"); rec == nil || rec.ID != id {
		t.Fatal("ByProvider")
	}
	if rec, _ := s.ByProvider(ctx, "github"); rec != nil {
		t.Fatal("absent provider")
	}
	_ = s.SetStatus(ctx, id, StatusRevoked)
	if l, _ := s.List(ctx); l[0].Status != StatusRevoked || l[0].CheckedAt == nil {
		t.Fatal("status")
	}
	if err := s.Delete(ctx, id); err != nil {
		t.Fatal(err)
	}
	if err := s.Delete(ctx, id); !errors.Is(err, ErrNotFound) {
		t.Fatal("double delete")
	}
	var _ = sql.ErrNoRows
}

func TestRestoreReplacesAnAccountThatWasRelinkedUnderANewID(t *testing.T) {
	ctx := context.Background()
	old, _ := newSvc(t, 1)
	k, _ := ecdh.X25519().GenerateKey(rand.Reader)
	_ = old.RegisterEscrowKey(ctx, b64(k.PublicKey().Bytes()))
	oldID, _ := old.Upsert(ctx, "google", "a", "a@x", nil, json.RawMessage(`{"refresh_token":"OLD"}`))
	blobs, _ := old.EscrowBlobs(ctx)

	fresh, _ := newSvc(t, 2)
	newID, _ := fresh.Upsert(ctx, "google", "a", "a@x", nil, json.RawMessage(`{"refresh_token":"NEW"}`)) // re-linked during onboarding
	if newID == oldID {
		t.Fatal("setup: ids must differ")
	}
	if n, err := fresh.Restore(ctx, b64(k.Bytes()), blobs); err != nil || n != 1 {
		t.Fatalf("restore: %d %v", n, err)
	}
	list, _ := fresh.List(ctx)
	if len(list) != 1 || list[0].ID != oldID {
		t.Fatalf("exactly one record, with the vault's id, must remain: %+v", list)
	}
	if got, _ := fresh.Secret(ctx, oldID); !strings.Contains(string(got), "OLD") {
		t.Fatal("restored secret must win")
	}
}
