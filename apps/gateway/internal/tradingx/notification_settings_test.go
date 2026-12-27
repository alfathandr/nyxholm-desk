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
