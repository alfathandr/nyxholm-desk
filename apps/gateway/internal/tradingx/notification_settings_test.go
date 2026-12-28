package tradingx

import (
	"errors"
	"slices"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/pgtest"
)

func TestNormalizePhoneAndMask(t *testing.T) {
	for in, want := range map[string]string{
		"0812-3456-7890":    "6281234567890",
		"+62 812 3456 7890": "6281234567890",
		"(0812) 3456.7890":  "6281234567890",
		"62 0812-3456-7890": "6281234567890",
		"006281234567890":   "6281234567890",
		"6281234567890":     "6281234567890",
	} {
		if got, err := NormalizePhone(in); err != nil || got != want {
			t.Errorf("%q -> %q err=%v want %q", in, got, err, want)
		}
	}
	for _, bad := range []string{"", "abc", "123", "1234567", "08123456789012345678", "120363000@g.us", "6281234567890@c.us"} {
		if _, err := NormalizePhone(bad); !errors.Is(err, ErrInvalidNotificationConfig) {
			t.Errorf("expected error for %q, got %v", bad, err)
		}
	}
	if got := MaskWARecipient("6281234564821"); got != "+62 812-••••-4821" {
		t.Errorf("mask = %q", got)
	}
}

func TestNotificationSettingsBelongToOneUser(t *testing.T) {
	st, err := store.Open(t.Context(), pgtest.URL(t))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	for _, id := range []string{"a", "b"} {
		if _, err := st.DB.Exec(`INSERT INTO users (id, email, name, password_hash, role, created_at) VALUES ($1, $2, $1, 'x', 'user', 0)`, id, id+"@example.com"); err != nil {
			t.Fatal(err)
		}
	}
	a, b := owner.With(t.Context(), "a"), owner.With(t.Context(), "b")
	in := NotificationSettings{Enabled: true, Number: "0812-3456-7890", Categories: []string{CategoryRatchet, CategoryExecution, CategoryRatchet}}
	if _, err := SaveNotificationSettings(a, st.DB, in); err != nil {
		t.Fatal(err)
	}
	got, err := LoadNotificationSettings(a, st.DB)
	if err != nil || !got.Enabled || got.Number != "6281234567890" || !slices.Equal(got.Categories, []string{CategoryExecution, CategoryRatchet}) {
		t.Fatalf("a: %+v %v", got, err)
	}
	if !got.Wants(CategoryExecution) || got.Wants(CategorySystemHealth) {
		t.Fatalf("wants: %+v", got)
	}
	got, err = LoadNotificationSettings(b, st.DB)
	if err != nil || got.Enabled || got.Number != "" || !slices.Equal(got.Categories, AllWACategories) {
		t.Fatalf("b never saved: %+v %v", got, err)
	}
	for _, bad := range []NotificationSettings{{Enabled: true}, {Number: "abc"}, {Categories: []string{"lain"}}} {
		if _, err := SaveNotificationSettings(b, st.DB, bad); !errors.Is(err, ErrInvalidNotificationConfig) {
			t.Errorf("%+v must be refused: %v", bad, err)
		}
	}
	if _, err := SaveNotificationSettings(t.Context(), st.DB, NotificationSettings{}); err == nil {
		t.Error("settings without an owner must not be stored")
	}
}

func TestEventCategoryAndSeverity(t *testing.T) {
	want := map[string]string{
		"position_opened": CategoryExecution, "position_closed": CategoryExecution, "position_partial": CategoryExecution,
		"sltp_modified": CategoryRatchet, "ratchet": CategoryRatchet,
		"audit_loss": CategoryAuditCooldown, "cooldown_started": CategoryAuditCooldown, "reevaluation": CategoryAuditCooldown,
		"feed_stale": CategorySystemHealth, "order_rejected": CategorySystemHealth, "requote": CategorySystemHealth,
		"llm_timeout": CategorySystemHealth, "router_fallback": CategorySystemHealth, "bucket_low": CategorySystemHealth,
		"daily_journal": CategoryDailyReport, "price_alarm": CategoryAlarm, "margin_low": CategoryAlarm,
	}
	for ev, c := range want {
		if got, ok := EventCategory(ev); !ok || got != c {
			t.Errorf("%s -> %q,%v want %q", ev, got, ok, c)
		}
	}
	if _, ok := EventCategory("nope"); ok {
		t.Error("unknown event must not map")
	}
	if !SkipBySeverity("INFO", CategoryExecution) || SkipBySeverity("info", CategoryDailyReport) || SkipBySeverity("", CategoryExecution) {
		t.Error("severity rule broken")
	}
}

func TestNormalizePhonesAndPerAccountSettings(t *testing.T) {
	got, err := NormalizePhones([]string{"0812-3456-7890", "", "+62 812 3456 7890", "0899-1122-3344"})
	if err != nil {
		t.Fatal(err)
	}
	want := []string{"6281234567890", "6289911223344"}
	if !slices.Equal(got, want) {
		t.Fatalf("got %v want %v", got, want)
	}
	tooMany := make([]string, MaxWANumbersPerAccount+1)
	for i := range tooMany {
		tooMany[i] = "62812000000" + string(rune('0'+(i%10))) + string(rune('0'+(i/10)))
	}
	if _, err := NormalizePhones(tooMany); !errors.Is(err, ErrInvalidNotificationConfig) {
		t.Fatalf("expected cap error, got %v", err)
	}

	st, err := store.Open(t.Context(), pgtest.URL(t))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	_, _ = st.DB.Exec(`INSERT INTO users (id, email, name, password_hash, role, created_at) VALUES ('u1', 'u1@example.com', 'U1', 'x', 'user', 0)`)
	_, _ = st.DB.Exec(`INSERT INTO exness_accounts (id, alias, account_id, sealed_api_key, sealed_api_secret, created_at, updated_at, user_id) VALUES
		('acct-a', 'Akun A', '10001', '', '', 0, 0, 'u1'),
		('acct-b', 'Akun B', '10002', '', '', 0, 0, 'u1')`)
	ctx := owner.With(t.Context(), "u1")
	if _, err := SaveAccountNotificationSettings(ctx, st.DB, "acct-a", NotificationSettings{
		Enabled:    true,
		Numbers:    []string{"0812-3456-7890", "0899-1122-3344"},
		Categories: []string{CategoryExecution},
	}); err != nil {
		t.Fatal(err)
	}
	if _, err := SaveAccountNotificationSettings(ctx, st.DB, "acct-b", NotificationSettings{
		Enabled:    true,
		Numbers:    []string{"0813-9988-7766"},
		Categories: []string{CategoryAlarm},
	}); err != nil {
		t.Fatal(err)
	}
	a, err := LoadAccountNotificationSettings(ctx, st.DB, "acct-a")
	if err != nil || !slices.Equal(a.Numbers, want) || a.Number != want[0] || !slices.Equal(a.Categories, []string{CategoryExecution}) {
		t.Fatalf("acct-a: %+v err=%v", a, err)
	}
	b, err := LoadAccountNotificationSettings(ctx, st.DB, "acct-b")
	if err != nil || !slices.Equal(b.Numbers, []string{"6281399887766"}) || !slices.Equal(b.Categories, []string{CategoryAlarm}) {
		t.Fatalf("acct-b: %+v err=%v", b, err)
	}
}
