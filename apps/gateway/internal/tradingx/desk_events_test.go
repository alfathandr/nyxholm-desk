package tradingx

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/pgtest"
)

func deskTestDB(t *testing.T) (context.Context, *store.Store) {
	t.Helper()
	ctx := context.Background()
	st, err := store.Open(ctx, pgtest.URL(t))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	return ctx, st
}

func TestDeskEventQueryFiltersAndPagination(t *testing.T) {
	ctx, st := deskTestDB(t)
	base := time.Date(2026, 12, 12, 10, 0, 0, 0, time.UTC)
	for i := 0; i < 5; i++ {
		ev := NewDeskEvent(base.Add(time.Duration(i) * time.Minute))
		ev.AccountID, ev.Category, ev.Event, ev.Severity = "acc1", CategoryExecution, "position_closed", DeskSeverityActionable
		ev.RenderedMessage = "close nomor " + string(rune('A'+i))
		if i == 4 {
			ev.AccountID, ev.Category, ev.Severity, ev.RenderedMessage = "acc2", CategorySystemHealth, DeskSeverityCritical, "feed stale 90 detik"
		}
		if err := InsertDeskEvent(ctx, st.DB, ev); err != nil {
			t.Fatal(err)
		}
	}
	page1, next, err := ListDeskEvents(ctx, st.DB, DeskEventQuery{Limit: 2})
	if err != nil || len(page1) != 2 || next == "" {
		t.Fatalf("page1 %d next=%q err=%v", len(page1), next, err)
	}
	if page1[0].Category != CategorySystemHealth {
		t.Fatalf("newest first expected, got %s", page1[0].Category)
	}
	page2, next2, _ := ListDeskEvents(ctx, st.DB, DeskEventQuery{Limit: 2, Cursor: next})
	page3, next3, _ := ListDeskEvents(ctx, st.DB, DeskEventQuery{Limit: 2, Cursor: next2})
	if len(page2) != 2 || len(page3) != 1 || next3 != "" {
		t.Fatalf("pagination: %d %d %q", len(page2), len(page3), next3)
	}
	cases := []struct {
		q    DeskEventQuery
		want int
	}{
		{DeskEventQuery{AccountID: "acc1"}, 4},
		{DeskEventQuery{Category: CategorySystemHealth}, 1},
		{DeskEventQuery{Severity: "critical"}, 1},
		{DeskEventQuery{DateWib: "2026-12-12"}, 5},
		{DeskEventQuery{DateWib: "2026-12-11"}, 0},
		{DeskEventQuery{Q: "stale 90"}, 1},
		{DeskEventQuery{Q: "100%"}, 0},
		{DeskEventQuery{From: "2026-12-12T10:02:00Z", To: "2026-12-12T10:03:30Z"}, 2},
		{DeskEventQuery{From: "2026-12-12", To: "2026-12-12"}, 5},
	}
	for i, c := range cases {
		got, _, err := ListDeskEvents(ctx, st.DB, c.q)
		if err != nil || len(got) != c.want {
			t.Errorf("case %d: got %d want %d err=%v", i, len(got), c.want, err)
		}
	}
	if _, _, err := ListDeskEvents(ctx, st.DB, DeskEventQuery{Severity: "x"}); !errors.Is(err, ErrInvalidDeskQuery) {
		t.Errorf("bad severity: %v", err)
	}
	if got, err := GetDeskEvent(ctx, st.DB, page1[0].ID); err != nil || got.ID != page1[0].ID {
		t.Errorf("get: %v", err)
	}
	if _, err := GetDeskEvent(ctx, st.DB, "nope"); !errors.Is(err, ErrDeskEventNotFound) {
		t.Errorf("missing: %v", err)
	}
}

func TestDeskEventRetentionCleanup(t *testing.T) {
	ctx, st := deskTestDB(t)
	now := time.Date(2026, 12, 12, 0, 0, 0, 0, time.UTC)
	for _, age := range []int{10, 179, 181, 400} {
		ev := NewDeskEvent(now.Add(-time.Duration(age) * 24 * time.Hour))
		ev.Category, ev.Event, ev.Severity = CategorySystemHealth, "feed_stale", DeskSeverityActionable
		if err := InsertDeskEvent(ctx, st.DB, ev); err != nil {
			t.Fatal(err)
		}
	}
	n, err := CleanupDeskEvents(ctx, st.DB, now, 0)
	if err != nil || n != 2 {
		t.Fatalf("deleted %d err=%v", n, err)
	}
	left, _, _ := ListDeskEvents(ctx, st.DB, DeskEventQuery{})
	if len(left) != 2 {
		t.Fatalf("left %d", len(left))
	}
}

func TestDeskIDsSortable(t *testing.T) {
	now := time.Now()
	a, b := NewDeskEventID(now), NewDeskEventID(now)
	if len(a) != 26 || a >= b {
		t.Fatalf("ids not monotonic: %s %s", a, b)
	}
	if ts := FormatTSWib(time.Date(2026, 12, 12, 17, 5, 9, 0, time.UTC)); ts != "2026-12-13 00:05:09 WIB" {
		t.Fatalf("wib %q", ts)
	}
}

type fakeLLM struct {
	delay   time.Duration
	content string
	err     error
}

func (f fakeLLM) Invoke(ctx context.Context, role string, req AIRouterRequest) (AIRouterResult, error) {
	if role != RoleWhatsAppMessageComposer {
		return AIRouterResult{}, errors.New("wrong role")
	}
	select {
	case <-time.After(f.delay):
	case <-ctx.Done():
		return AIRouterResult{}, ctx.Err()
	}
	if f.err != nil {
		return AIRouterResult{}, f.err
	}
	return AIRouterResult{AIRouterRuntimeResult: AIRouterRuntimeResult{Content: f.content, ModelName: "fake-1"}}, nil
}

const detSample = "🎯 *CLOSE SEBAGIAN*\n• Akun: *Utama* (Cent USC)\n• Instrumen: *XAU/USD*\n• PnL: *+$12,40 (≈ Rp 207.080)*\n• Lot: *0.05*"

func TestComposerValidation(t *testing.T) {
	payload := `{"netPnl":"12.40"}`
	good := "🎯 Akun *Utama* (Cent USC) menutup XAU/USD 0.05 lot dengan PnL +$12,40 (≈ Rp 207.080)."
	if err := ValidateComposed(detSample, payload, "2026-12-12 10:00:00 WIB", good); err != nil {
		t.Fatalf("good rejected: %v", err)
	}
	bad := map[string]string{
		"altered number":  strings.Replace(good, "207.080", "207.800", 1),
		"missing number":  "🎯 XAU/USD ditutup, PnL +$12,40.",
		"em dash":         good + " \u2014 selesai",
		"bukan melainkan": good + " Bukan kerugian, melainkan profit.",
		"two emoji":       good + " ✅",
		"new number":      good + " Saldo 999",
		"empty":           "  ",
	}
	for name, out := range bad {
		if ValidateComposed(detSample, payload, "2026-12-12 10:00:00 WIB", out) == nil {
			t.Errorf("%s accepted", name)
		}
	}
}

func TestComposerTimeoutAndFallback(t *testing.T) {
	in := ComposeInput{Event: NewDeskEvent(time.Now()), Deterministic: detSample}
	c := &MessageComposer{LLM: fakeLLM{delay: 2 * time.Second, content: detSample}, Timeout: 80 * time.Millisecond}
	start := time.Now()
	res := c.Compose(context.Background(), in)
	if res.Composer != "deterministic" || res.Text != detSample || res.Err == "" || time.Since(start) > time.Second {
		t.Fatalf("timeout fallback wrong: %+v in %s", res, time.Since(start))
	}
	c = &MessageComposer{LLM: fakeLLM{err: &AllModelsFailedError{Role: RoleWhatsAppMessageComposer}}, Timeout: time.Second}
	if res := c.Compose(context.Background(), in); res.Composer != "deterministic" {
		t.Fatalf("all failed: %+v", res)
	}
	c = &MessageComposer{LLM: fakeLLM{content: strings.Replace(detSample, "0.05", "0.5", 1)}, Timeout: time.Second}
	if res := c.Compose(context.Background(), in); res.Composer != "deterministic" || !strings.Contains(res.Err, "validation") {
		t.Fatalf("altered number accepted: %+v", res)
	}
	c = &MessageComposer{LLM: fakeLLM{content: detSample}, Timeout: time.Second}
	if res := c.Compose(context.Background(), in); res.Composer != "llm:fake-1" {
		t.Fatalf("valid output rejected: %+v", res)
	}
}

func TestDeterministicDeskMessages(t *testing.T) {
	at := time.Date(2026, 12, 12, 3, 0, 0, 0, time.UTC)
	acct := DeskAccount{ID: "a", Alias: "Utama", Type: "Cent USC", Currency: "USC"}
	cases := map[string]TradeNotificationEvent{
		"Cek ulang: *2026-12-12 11:00:00 WIB*": {Event: "cooldown_started", Reason: "3 loss", RecheckAt: "2026-12-12T04:00:00Z"},
		"Umur harga terakhir: *75 detik*":      {Event: "feed_stale", AgeSeconds: "75"},
		"Alasan broker: Not enough money":      {Event: "order_rejected", Reason: "Not enough money"},
		"Alarm: *2655.00*":                     {Event: "price_alarm", AlarmPrice: "2655.00", CurrentPrice: "2656.10"},
		"Harga sekarang: *2656.10*":            {Event: "price_alarm", AlarmPrice: "2655.00", CurrentPrice: "2656.10"},
		"Stop out di: 0%. Broker":              {Event: "margin_low", MarginLevel: "149.00", StopOutLevel: "0"},
		"Sudah di level margin call":           {Event: "margin_low", MarginLevel: "29.00", MarginCall: true},
		"Lot minimum broker: *0.01*":           {Event: "bucket_low", MinLot: "0.01", RiskAmount: "50"},
		"Batas waktu: 4 detik":                 {Event: "llm_timeout", TimeoutSeconds: "4"},
	}
	start := time.Now()
	for want, ev := range cases {
		out := FormatDeskMessage(ev, nil, acct, at)
		if !strings.Contains(out, want) || !strings.Contains(out, "Utama (Cent USC)*") || !strings.Contains(out, "2026-12-12 10:00:00 WIB") {
			t.Errorf("%s missing in:\n%s", want, out)
		}
	}
	if time.Since(start) > 50*time.Millisecond {
		t.Errorf("formatting too slow")
	}
}
