package tradingx

import (
	"errors"
	"strings"
	"testing"
	"time"
)

// fakeFX mirrors fxrate.Service.Convert: cent currencies are divided by 100 before the rate.
type fakeFX struct {
	rate float64
	err  error
}

func (f fakeFX) Convert(amount float64, currency string) (float64, float64, time.Time, error) {
	if f.err != nil {
		return 0, 0, time.Time{}, f.err
	}
	if base, ok := centBase[strings.ToUpper(currency)]; ok && base != "" {
		amount /= 100
	}
	return amount * f.rate, f.rate, time.Unix(0, 0), nil
}

func TestMoneyWithIDR(t *testing.T) {
	fx := fakeFX{rate: 16500}
	cases := []struct {
		name, raw, cur, fallback string
		signed                   bool
		fx                       IDRConverter
		want                     string
	}{
		{"usd profit", "1.90", "USD", "+1.90 USD", true, fx, "+$1,90 (≈ Rp 31.350)"},
		{"usc keeps its code and converts by 100", "190", "USC", "+190 USC", true, fx, "+190,00 USC (≈ Rp 31.350)"},
		{"eur account", "10", "EUR", "+10.00 EUR", true, fakeFX{rate: 19000}, "+€10,00 (≈ Rp 190.000)"},
		{"jpy account has no decimals", "1500", "JPY", "+1500 JPY", true, fakeFX{rate: 110}, "+¥1.500 (≈ Rp 165.000)"},
		{"idr account has no IDR sub line", "250000", "IDR", "+Rp 250000", true, fx, "+Rp 250.000"},
		{"lower case currency", "2", "usd", "+2.00 USD", true, fx, "+$2,00 (≈ Rp 33.000)"},
		{"usd loss", "-2.5", "USD", "-2.50 USD", true, fx, "-$2,50 (≈ -Rp 41.250)"},
		{"balance unsigned", "1234.5", "USD", "1234.50 USD", false, fx, "$1.234,50 (≈ Rp 20.369.250)"},
		{"no rate keeps line", "1.90", "USD", "+1.90 USD", true, fakeFX{err: errors.New("no rate")}, "+1.90 USD"},
		{"nil converter keeps line", "1.90", "USD", "+1.90 USD", true, nil, "+1.90 USD"},
		{"zero keeps line", "0", "USD", "0.00 USD", true, fx, "0.00 USD"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := moneyWithIDR(tc.fx, tc.raw, tc.cur, tc.fallback, tc.signed); got != tc.want {
				t.Fatalf("got %q, want %q", got, tc.want)
			}
		})
	}
}

func TestFormatTradeNotificationMessageFXCloseLines(t *testing.T) {
	ev := TradeNotificationEvent{
		Event: "position_closed", Instrument: "XAUUSD", Side: "buy", Volume: "0.01",
		EntryPrice: "2400.00", ExitPrice: "2401.90", NetPnL: "190", Balance: "10190", Currency: "USC",
		CloseTrigger: "tp",
	}
	msg := FormatTradeNotificationMessageFX(ev, fakeFX{rate: 16500})
	if !strings.Contains(msg, "+190,00 USC (≈ Rp 31.350)") {
		t.Fatalf("net pnl line missing IDR conversion:\n%s", msg)
	}
	if !strings.Contains(msg, "10.190,00 USC (≈ Rp 1.681.350)") {
		t.Fatalf("balance line missing IDR conversion:\n%s", msg)
	}
	plain := FormatTradeNotificationMessageFX(ev, fakeFX{err: errors.New("no rate")})
	if strings.Contains(plain, "Rp") {
		t.Fatalf("IDR part must be omitted without a rate:\n%s", plain)
	}
	if plain != FormatTradeNotificationMessage(ev) {
		t.Fatalf("no-rate output must equal the legacy formatter")
	}
}
