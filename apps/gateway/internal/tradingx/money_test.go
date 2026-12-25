package tradingx

import (
	"strings"
	"testing"
)

func TestFormatMoneyIndoPerCurrency(t *testing.T) {
	cases := []struct {
		v      float64
		cur    string
		signed bool
		want   string
	}{
		{1234.5, "USD", false, "$1.234,50"},
		{-3, "USD", true, "-$3,00"},
		{0, "USD", true, "$0,00"},
		{12.34, "EUR", true, "+€12,34"},
		{1500, "JPY", false, "¥1.500"},
		{-1500.4, "JPY", true, "-¥1.500"},
		{250000, "IDR", false, "Rp 250.000"},
		{190, "USC", true, "+190,00 USC"},
		{1000, "EUC", false, "1.000,00 EUC"},
		{20, "aud", false, "20,00 AUD"},
		{5, "", false, "$5,00"},
	}
	for _, tc := range cases {
		if got := formatMoneyIndo(tc.v, tc.cur, tc.signed); got != tc.want {
			t.Errorf("formatMoneyIndo(%v,%q,%v) = %q, want %q", tc.v, tc.cur, tc.signed, got, tc.want)
		}
	}
}

func TestSltpMessageUsesEventCurrency(t *testing.T) {
	ev := TradeNotificationEvent{
		Event: "sltp_modified", Instrument: "XAUUSD", Side: "buy", Volume: "0.05",
		EntryPrice: "2640.08", CurrentPrice: "2646.50", StopLoss: "2641.00", OldStopLoss: "2630.00",
		LockedPnL: "50", FloatingPnL: "120", Currency: "USC", ChangeKind: "sl_plus",
	}
	msg := FormatTradeNotificationMessageFX(ev, fakeFX{rate: 16500})
	if strings.Contains(msg, "$") {
		t.Fatalf("cent account must not show dollars:\n%s", msg)
	}
	if !strings.Contains(msg, "USC") {
		t.Fatalf("currency code missing:\n%s", msg)
	}
	ev.Currency = "EUR"
	msg = FormatTradeNotificationMessageFX(ev, fakeFX{rate: 19000})
	if !strings.Contains(msg, "€") || strings.Contains(msg, "$") {
		t.Fatalf("EUR account must show euro only:\n%s", msg)
	}
	ev.Currency = "IDR"
	ev.LockedPnL, ev.FloatingPnL = "50000", "120000"
	msg = FormatTradeNotificationMessageFX(ev, fakeFX{rate: 1})
	if strings.Contains(msg, "≈") || !strings.Contains(msg, "Rp") {
		t.Fatalf("IDR account needs Rp and no IDR sub line:\n%s", msg)
	}
}
