package exnessacct

import (
	"bytes"
	"context"
	"database/sql"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
)

// Layout of a sealed blob (see crypto.Envelope.Seal): v(1) | nonceK(12) | wrappedDEK(48) | nonceD(12) | ct.
const (
	blobNonceK = 1
	blobNonceD = 1 + 12 + 48
)

func sealedBlobs(t *testing.T, db *sql.DB, id string) (key, secret []byte) {
	t.Helper()
	if err := db.QueryRow(`SELECT sealed_api_key, sealed_api_secret FROM exness_accounts WHERE id=$1`, id).Scan(&key, &secret); err != nil {
		t.Fatal(err)
	}
	return
}

func TestSealedBlobsUseUniqueNoncesAndNeverContainPlaintext(t *testing.T) {
	ctx := context.Background()
	s := newSvc(t)
	seenK, seenD := map[string]bool{}, map[string]bool{}
	seenCT := map[string]bool{}
	for i := 0; i < 20; i++ {
		// Same plaintext every time: only fresh nonces and DEKs can make the blobs differ.
		a, err := s.Create(ctx, Input{Alias: "A" + string(rune('a'+i)), AccountID: "99887766", APIKey: "SAME-KEY-VALUE", APISecret: "SAME-KEY-VALUE", Mode: "demo"})
		if err != nil {
			t.Fatal(err)
		}
		k, sec := sealedBlobs(t, s.DB, a.ID)
		for _, b := range [][]byte{k, sec} {
			if len(b) < blobNonceD+12+16 || b[0] != 1 {
				t.Fatalf("unexpected blob shape: len=%d v=%d", len(b), b[0])
			}
			nk, nd := string(b[blobNonceK:blobNonceK+12]), string(b[blobNonceD:blobNonceD+12])
			if seenK[nk] || seenD[nd] {
				t.Fatal("nonce reused across encryptions")
			}
			seenK[nk], seenD[nd] = true, true
			ct := string(b[blobNonceD+12:])
			if seenCT[ct] {
				t.Fatal("identical ciphertext for identical plaintext (DEK/nonce reuse)")
			}
			seenCT[ct] = true
			if bytes.Contains(b, []byte("SAME-KEY-VALUE")) {
				t.Fatal("plaintext visible in sealed blob")
			}
		}
	}
	if len(seenD) != 40 {
		t.Fatalf("want 40 unique data nonces, got %d", len(seenD))
	}
}

func TestStoredTamperIsRejected(t *testing.T) {
	ctx := context.Background()
	s := newSvc(t)
	a, err := s.Create(ctx, in("Utama"))
	if err != nil {
		t.Fatal(err)
	}
	k, _ := sealedBlobs(t, s.DB, a.ID)
	// Flip one bit in each region: key nonce, wrapped DEK, data nonce, ciphertext/tag, version byte.
	for name, off := range map[string]int{"version": 0, "nonceK": blobNonceK, "wrappedDEK": blobNonceK + 12 + 3, "nonceD": blobNonceD, "ciphertext": len(k) - 1} {
		bad := append([]byte(nil), k...)
		bad[off] ^= 0x01
		if _, err := s.DB.Exec(`UPDATE exness_accounts SET sealed_api_key=$1 WHERE id=$2`, bad, a.ID); err != nil {
			t.Fatal(err)
		}
		if c, err := s.Credentials(ctx, a.ID); err == nil || c.APIKey != "" || c.APISecret != "" {
			t.Fatalf("%s tamper accepted: %+v %v", name, c, err)
		}
	}
	// Truncation is rejected as well.
	if _, err := s.DB.Exec(`UPDATE exness_accounts SET sealed_api_key=$1 WHERE id=$2`, k[:20], a.ID); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Credentials(ctx, a.ID); err == nil {
		t.Fatal("truncated blob accepted")
	}
	// Restoring the original blob works again, so the failures above came from the tamper only.
	if _, err := s.DB.Exec(`UPDATE exness_accounts SET sealed_api_key=$1 WHERE id=$2`, k, a.ID); err != nil {
		t.Fatal(err)
	}
	if c, err := s.Credentials(ctx, a.ID); err != nil || c.APIKey != "KEY-abc" {
		t.Fatalf("restore: %+v %v", c, err)
	}
}

func TestWrongKEKIsRejected(t *testing.T) {
	ctx := context.Background()
	s := newSvc(t)
	a, err := s.Create(ctx, in("Utama"))
	if err != nil {
		t.Fatal(err)
	}
	other, err := crypto.NewEnvelope(bytes.Repeat([]byte{8}, 32))
	if err != nil {
		t.Fatal(err)
	}
	s2 := New(s.DB, other)
	c, err := s2.Credentials(ctx, a.ID)
	if err == nil || c.APIKey != "" || c.APISecret != "" {
		t.Fatalf("wrong KEK opened the secrets: %+v %v", c, err)
	}
	if _, err := crypto.NewEnvelope(bytes.Repeat([]byte{1}, 31)); err == nil {
		t.Fatal("short KEK accepted")
	}
}
