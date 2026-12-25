package tradingx

import (
	"context"
	"database/sql"
	"os"
	"strings"
	"testing"

	_ "modernc.org/sqlite"
)

func newRecipientDB(t *testing.T) *sql.DB {
	t.Helper()
	db, err := sql.Open("sqlite", ":memory:")
	if err != nil {
		t.Fatal(err)
	}
	db.SetMaxOpenConns(1)
	t.Cleanup(func() { _ = db.Close() })
	return db
}

func TestNormalizeAndMask(t *testing.T) {
	cases := map[string]string{
		"0812-3456-7890":    "6281234567890",
		"+62 812 3456 7890": "6281234567890",
		"(0812) 3456.7890":  "6281234567890",
		"62 0812-3456-7890": "6281234567890",
		"006281234567890":   "6281234567890",
		"6281234567890":     "6281234567890",
		"12345@g.us":        "12345@g.us",
	}
	for in, want := range cases {
		got, err := NormalizeWARecipient(in)
		if err != nil || got != want {
			t.Errorf("%q -> %q err=%v want %q", in, got, err, want)
		}
	}
	for _, bad := range []string{"", "abc", "123", "08123456789012345678"} {
		if _, err := NormalizeWARecipient(bad); err == nil {
			t.Errorf("expected error for %q", bad)
		}
	}
	if got := MaskWARecipient("6281234564821"); got != "+62 812-••••-4821" {
		t.Errorf("mask = %q", got)
	}
	if got := MaskWARecipient("120363@g.us"); strings.Contains(got, "120363") && !strings.HasSuffix(got, "0363") {
		t.Errorf("group mask leaks: %q", got)
	}
}

func TestEventCategoryAndSeverity(t *testing.T) {
	want := map[string]string{
		"position_opened": CategoryExecution, "position_closed": CategoryExecution, "position_partial": CategoryExecution,
		"sltp_modified": CategoryRatchet, "ratchet": CategoryRatchet,
		"audit_loss": CategoryAuditCooldown, "cooldown_started": CategoryAuditCooldown, "reevaluation": CategoryAuditCooldown,
		"feed_stale": CategorySystemHealth, "order_rejected": CategorySystemHealth, "requote": CategorySystemHealth,
		"llm_timeout": CategorySystemHealth, "router_fallback": CategorySystemHealth, "bucket_low": CategorySystemHealth,
		"daily_journal": CategoryDailyReport,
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

func TestSelectRecipients(t *testing.T) {
	all := []WARecipient{
		{ID: "a", Enabled: true, AccountScope: ScopeAll, Categories: []string{CategoryExecution}},
		{ID: "b", Enabled: false, AccountScope: ScopeAll, Categories: []string{CategoryExecution}},
		{ID: "c", Enabled: true, AccountScope: ScopeSelected, AccountIDs: []string{"acc1"}, Categories: []string{CategoryExecution, CategoryRatchet}},
		{ID: "d", Enabled: true, AccountScope: ScopeAll, Categories: []string{CategoryRatchet}},
	}
	ids := func(c, acc string) string {
		var s string
		for _, r := range SelectRecipients(all, c, acc) {
			s += r.ID
		}
		return s
	}
	if got := ids(CategoryExecution, "acc1"); got != "ac" {
		t.Errorf("exec acc1 = %q", got)
	}
	if got := ids(CategoryExecution, "acc2"); got != "a" {
		t.Errorf("exec acc2 = %q", got)
	}
	if got := ids(CategoryExecution, ""); got != "a" {
		t.Errorf("exec no account = %q", got)
	}
	if got := ids(CategoryRatchet, "acc1"); got != "cd" {
		t.Errorf("ratchet acc1 = %q", got)
	}
	if got := ids(CategoryDailyReport, "acc1"); got != "" {
		t.Errorf("daily = %q", got)
	}
}

func TestLegacyRecipientsMigration(t *testing.T) {
	db := newRecipientDB(t)
	ctx := context.Background()
	for _, f := range []string{"0021_trading_notifications.sql", "0022_trading_notifications_sltp.sql", "0028_trading_wa_recipients.sql"} {
		if f == "0028_trading_wa_recipients.sql" {
			if _, err := db.Exec(`INSERT INTO trading_wa_notifications (id, enabled, wa_session, recipients, notify_open, notify_close, notify_sltp) VALUES (1,1,'main','["6281111111111","6282222222222"]',1,0,0)`); err != nil {
				t.Fatal(err)
			}
		}
		b, err := os.ReadFile("../store/migrations/" + f)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := db.Exec(string(b)); err != nil {
			t.Fatalf("%s: %v", f, err)
		}
	}
	list, err := ListWARecipients(ctx, db)
	if err != nil || len(list) != 2 {
		t.Fatalf("list=%+v err=%v", list, err)
	}
	if list[0].Label != "Penerima 1" || list[1].Label != "Penerima 2" || !list[0].Enabled || list[0].AccountScope != ScopeAll {
		t.Fatalf("unexpected rows %+v", list)
	}
	if got := strings.Join(list[0].Categories, ","); got != "execution,audit_cooldown,system_health,daily_report" {
		t.Fatalf("categories = %s", got)
	}
}

func TestRecipientCRUDAndLimit(t *testing.T) {
	db := newRecipientDB(t)
	ctx := context.Background()
	if _, err := db.Exec(`CREATE TABLE trading_wa_recipients (id TEXT PRIMARY KEY, label TEXT NOT NULL DEFAULT '', number TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, account_scope TEXT NOT NULL DEFAULT 'all', account_ids TEXT NOT NULL DEFAULT '[]', categories TEXT NOT NULL DEFAULT '[]', created_at INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL DEFAULT 0)`); err != nil {
		t.Fatal(err)
	}
	r, err := CreateWARecipient(ctx, db, WARecipientInput{Number: "0812-3456-7890", AccountScope: ScopeSelected, AccountIDs: []string{"x"}, Categories: []string{CategoryExecution}})
	if err != nil || r.Number != "6281234567890" || r.Label != "Penerima 1" {
		t.Fatalf("create: %+v %v", r, err)
	}
	if _, err := CreateWARecipient(ctx, db, WARecipientInput{Number: "+62 812 3456 7890"}); err == nil {
		t.Fatal("duplicate must fail")
	}
	if _, err := CreateWARecipient(ctx, db, WARecipientInput{Number: "081111111111", AccountScope: ScopeSelected}); err == nil {
		t.Fatal("selected scope without accounts must fail")
	}
	if _, err := CreateWARecipient(ctx, db, WARecipientInput{Number: "081111111111", Categories: []string{"bogus"}}); err == nil {
		t.Fatal("bad category must fail")
	}
	u, err := UpdateWARecipient(ctx, db, r.ID, WARecipientInput{Label: "Owner", AccountScope: ScopeAll, Categories: []string{CategoryRatchet}})
	if err != nil || u.Label != "Owner" || u.Number != r.Number || u.AccountScope != ScopeAll || len(u.AccountIDs) != 0 {
		t.Fatalf("update: %+v %v", u, err)
	}
	if e, err := SetWARecipientEnabled(ctx, db, r.ID, false); err != nil || e.Enabled {
		t.Fatalf("enable: %+v %v", e, err)
	}
	if err := DeleteWARecipient(ctx, db, r.ID); err != nil {
		t.Fatal(err)
	}
	if err := DeleteWARecipient(ctx, db, r.ID); err != ErrRecipientNotFound {
		t.Fatalf("want not found, got %v", err)
	}
	for i := 0; i < 25; i++ {
		if _, err := CreateWARecipient(ctx, db, WARecipientInput{Number: "62811000" + strings.Repeat("0", 4-len(itoa(i))) + itoa(i)}); err != nil {
			t.Fatalf("create %d: %v", i, err)
		}
	}
	if _, err := CreateWARecipient(ctx, db, WARecipientInput{Number: "628199999999"}); err == nil {
		t.Fatal("26th recipient must fail")
	}
}

func itoa(i int) string {
	if i == 0 {
		return "0"
	}
	s := ""
	for i > 0 {
		s = string(rune('0'+i%10)) + s
		i /= 10
	}
	return s
}

func TestSampleEventsFormat(t *testing.T) {
	for _, c := range AllWACategories {
		ev, ok := SampleNotificationEvent(c)
		if !ok {
			t.Fatalf("no sample for %s", c)
		}
		if got, _ := EventCategory(ev.Event); got != c {
			t.Errorf("sample for %s has category %s", c, got)
		}
		if txt := FormatTradeNotificationMessageFX(ev, nil); strings.TrimSpace(txt) == "" {
			t.Errorf("empty preview for %s", c)
		}
	}
}
