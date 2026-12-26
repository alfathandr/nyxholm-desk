package exnessacct

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"strings"
	"sync"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/pgtest"
)

func newSvc(t *testing.T) *Service {
	t.Helper()
	st, err := store.Open(context.Background(), pgtest.URL(t))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	env, err := crypto.NewEnvelope(bytes.Repeat([]byte{7}, 32))
	if err != nil {
		t.Fatal(err)
	}
	return New(st.DB, env)
}

func in(alias string) Input {
	return Input{Alias: alias, AccountID: "1234 5678-4821", APIKey: "  KEY-abc\n", APISecret: "\tSECRET-xyz \n", Mode: "demo"}
}

func TestCRUDAndSealing(t *testing.T) {
	ctx := context.Background()
	s := newSvc(t)
	a, err := s.Create(ctx, in("Utama"))
	if err != nil {
		t.Fatal(err)
	}
	if a.AccountID != "123456784821" || a.AccountIDMasked != "••••4821" || a.Platform != "exness_api" || a.AccountType != "auto" || a.IsActive {
		t.Fatalf("unexpected account %+v", a)
	}
	var blob []byte
	if err := s.DB.QueryRow(`SELECT sealed_api_key FROM exness_accounts WHERE id=$1`, a.ID).Scan(&blob); err != nil {
		t.Fatal(err)
	}
	if bytes.Contains(blob, []byte("KEY-abc")) {
		t.Fatal("api key stored in plaintext")
	}
	c, err := s.Credentials(ctx, a.ID)
	if err != nil || c.APIKey != "KEY-abc" || c.APISecret != "SECRET-xyz" || c.AccountID != "123456784821" {
		t.Fatalf("roundtrip failed: %+v %v", c, err)
	}
	// aad binding: swapping blobs between accounts must fail.
	b, _ := s.Create(ctx, in("Kedua"))
	if _, err := s.DB.Exec(`UPDATE exness_accounts SET sealed_api_key=(SELECT sealed_api_key FROM exness_accounts WHERE id=$1) WHERE id=$2`, a.ID, b.ID); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Credentials(ctx, b.ID); err == nil {
		t.Fatal("expected aad mismatch")
	}

	// Update with empty secrets keeps them.
	up := in("Utama 2")
	up.APIKey, up.APISecret = "", ""
	got, err := s.Update(ctx, a.ID, up)
	if err != nil || got.Alias != "Utama 2" {
		t.Fatalf("update: %+v %v", got, err)
	}
	if c, _ := s.Credentials(ctx, a.ID); c.APIKey != "KEY-abc" || c.APISecret != "SECRET-xyz" {
		t.Fatalf("secrets changed on empty update: %+v", c)
	}
	up.APIKey = "NEW KEY"
	if _, err := s.Update(ctx, a.ID, up); err != nil {
		t.Fatal(err)
	}
	if c, _ := s.Credentials(ctx, a.ID); c.APIKey != "NEWKEY" || c.APISecret != "SECRET-xyz" {
		t.Fatalf("partial secret update wrong: %+v", c)
	}

	list, err := s.List(ctx)
	if err != nil || len(list) != 2 {
		t.Fatalf("list: %v %v", list, err)
	}
	raw, _ := json.Marshal(list)
	for _, bad := range []string{"NEWKEY", "SECRET-xyz", "KEY-abc", "123456784821", "sealed"} {
		if strings.Contains(string(raw), bad) {
			t.Fatalf("list JSON leaks %q: %s", bad, raw)
		}
	}
	if err := s.Delete(ctx, a.ID); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Get(ctx, a.ID); !errors.Is(err, ErrNotFound) {
		t.Fatalf("expected not found, got %v", err)
	}
	if err := s.Delete(ctx, a.ID); !errors.Is(err, ErrNotFound) {
		t.Fatalf("expected not found on second delete, got %v", err)
	}
}

func TestUpdateKeepsAccountIDWhenEmpty(t *testing.T) {
	ctx := context.Background()
	s := newSvc(t)
	a, err := s.Create(ctx, in("Utama"))
	if err != nil {
		t.Fatal(err)
	}
	up := in("Utama 2")
	up.AccountID, up.APIKey, up.APISecret = "", "", ""
	got, err := s.Update(ctx, a.ID, up)
	if err != nil || got.AccountID != "123456784821" || got.Alias != "Utama 2" {
		t.Fatalf("empty account id should keep stored id: %+v %v", got, err)
	}
	if c, _ := s.Credentials(ctx, a.ID); c.AccountID != "123456784821" {
		t.Fatalf("stored account id changed: %q", c.AccountID)
	}
	// A provided but invalid account id is still rejected.
	up.AccountID = "12ab"
	if _, err := s.Update(ctx, a.ID, up); !errors.Is(err, ErrValidation) {
		t.Fatalf("expected validation error, got %v", err)
	}
	// A provided new account id is stored.
	up.AccountID = "9988-7766"
	got, err = s.Update(ctx, a.ID, up)
	if err != nil || got.AccountID != "99887766" {
		t.Fatalf("new account id not stored: %+v %v", got, err)
	}
}

func TestValidation(t *testing.T) {
	ctx := context.Background()
	s := newSvc(t)
	cases := map[string]func(*Input){
		"empty alias":  func(i *Input) { i.Alias = "  " },
		"long alias":   func(i *Input) { i.Alias = strings.Repeat("a", 61) },
		"letters id":   func(i *Input) { i.AccountID = "12ab34" },
		"bad mode":     func(i *Input) { i.Mode = "paper" },
		"bad type":     func(i *Input) { i.AccountType = "vip" },
		"bad platform": func(i *Input) { i.Platform = "x" },
		"no key":       func(i *Input) { i.APIKey = " " },
		"bad url":      func(i *Input) { i.DiscoveryBaseURL = "ftp://x" },
	}
	for name, mut := range cases {
		i := in("ok")
		mut(&i)
		if _, err := s.Create(ctx, i); !errors.Is(err, ErrValidation) {
			t.Errorf("%s: expected validation error, got %v", name, err)
		}
	}
}

func TestOnlyOneActive(t *testing.T) {
	ctx := context.Background()
	s := newSvc(t)
	a, _ := s.Create(ctx, in("A"))
	b, _ := s.Create(ctx, in("B"))
	if _, err := s.SetActive(ctx, a.ID); err != nil {
		t.Fatal(err)
	}
	if _, err := s.SetActive(ctx, b.ID); err != nil {
		t.Fatal(err)
	}
	list, _ := s.List(ctx)
	n := 0
	for _, x := range list {
		if x.IsActive {
			n++
			if x.ID != b.ID {
				t.Fatalf("wrong active %s", x.ID)
			}
		}
	}
	if n != 1 {
		t.Fatalf("active count %d", n)
	}
	if c, err := s.ActiveCredentials(ctx); err != nil || c.ID != b.ID {
		t.Fatalf("active creds: %+v %v", c, err)
	}
	// The DB itself refuses a second active row.
	if _, err := s.DB.Exec(`UPDATE exness_accounts SET is_active=1 WHERE id=$1`, a.ID); err == nil {
		t.Fatal("unique index should block two active accounts")
	}
	// Disabling the active account deactivates it; disabled accounts cannot be activated.
	if got, err := s.Enable(ctx, b.ID, false); err != nil || got.IsActive || got.Enabled {
		t.Fatalf("disable: %+v %v", got, err)
	}
	if _, err := s.SetActive(ctx, b.ID); !errors.Is(err, ErrDisabled) {
		t.Fatalf("expected ErrDisabled, got %v", err)
	}
	if _, err := s.ActiveCredentials(ctx); !errors.Is(err, ErrNotFound) {
		t.Fatalf("expected no active, got %v", err)
	}
}

func TestRecordTest(t *testing.T) {
	ctx := context.Background()
	s := newSvc(t)
	a, _ := s.Create(ctx, in("A"))
	got, err := s.RecordTest(ctx, a.ID, TestResult{OK: true, Message: "ok", Currency: "usd", Leverage: 500, DetectedAccountType: "pro", SpecsSynced: true})
	if err != nil || got.LastTestStatus != "ok" || got.Currency != "USD" || got.Leverage != 500 || got.DetectedAccountType != "pro" || got.SpecSyncedAt == 0 {
		t.Fatalf("%+v %v", got, err)
	}
	got, _ = s.RecordTest(ctx, a.ID, TestResult{OK: false, Message: "bad key"})
	if got.LastTestStatus != "failed" || got.Currency != "USD" {
		t.Fatalf("%+v", got)
	}
}

func TestMask(t *testing.T) {
	if MaskAccountID("123456784821") != "••••4821" || MaskAccountID("12") != "••••12" || MaskAccountID("") != "" {
		t.Fatal("mask")
	}
}

func TestActivatedTogetherLeavesOneActive(t *testing.T) {
	s, ctx := newSvc(t), context.Background()
	var ids []string
	for _, alias := range []string{"a", "b", "c", "d"} {
		a, err := s.Create(ctx, in(alias))
		if err != nil {
			t.Fatal(err)
		}
		ids = append(ids, a.ID)
	}
	for range 5 {
		var wg sync.WaitGroup
		for _, id := range ids {
			wg.Go(func() {
				if _, err := s.SetActive(ctx, id); err != nil {
					t.Error(err)
				}
			})
		}
		wg.Wait()
		var n int
		if err := s.DB.QueryRow(`SELECT COUNT(*) FROM exness_accounts WHERE is_active=1`).Scan(&n); err != nil || n != 1 {
			t.Fatalf("active = %d (%v)", n, err)
		}
	}
}
