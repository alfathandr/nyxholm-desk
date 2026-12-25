package tradingx

import (
	"fmt"
	"math"
	"strings"
)

// centBase maps an Exness cent currency to the currency it is one hundredth of.
// Cent amounts are never shown with the symbol of the base currency (1 USC is not 1 USD).
var centBase = map[string]string{
	"USC": "USD", "EUC": "EUR", "GBC": "GBP", "CHC": "CHF", "AUC": "AUD",
	"CAC": "CAD", "IDC": "IDR", "VNC": "VND", "JPC": "JPY", "THC": "THB",
}

// zeroDecimalCurrencies are quoted without decimals by the broker. Cent currencies always keep 2.
var zeroDecimalCurrencies = map[string]bool{
	"JPY": true, "IDR": true, "KRW": true, "VND": true, "UGX": true, "UZS": true, "XOF": true, "HUF": true,
}

var currencySymbols = map[string]string{"USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥"}

func normCurrency(cur string) string {
	c := strings.ToUpper(strings.TrimSpace(cur))
	if c == "" {
		return "USD"
	}
	return c
}

// moneyDecimals is the number of decimals printed for amounts in the account currency.
func moneyDecimals(cur string) int {
	if zeroDecimalCurrencies[normCurrency(cur)] {
		return 0
	}
	return 2
}

// groupDigits writes n with dot grouping: 1234567 -> "1.234.567".
func groupDigits(n int64) string {
	return formatIDRInteger(float64(n))
}

// formatMoneyIndo renders an amount in the account currency, Indonesian number style
// (dot for thousands, comma for decimals): "$1.234,50", "Rp 250.000", "¥1.500", "1.500,00 USC".
// Unknown currencies and every cent currency use the ISO code as suffix.
func formatMoneyIndo(v float64, currency string, signed bool) string {
	cur := normCurrency(currency)
	digits := moneyDecimals(cur)
	scale := math.Pow10(digits)
	units := int64(math.Round(math.Abs(v) * scale))
	whole := groupDigits(units / int64(scale))
	num := whole
	if digits > 0 {
		num = fmt.Sprintf("%s,%0*d", whole, digits, units%int64(scale))
	}
	var body string
	switch {
	case cur == "IDR":
		body = "Rp " + num
	case currencySymbols[cur] != "":
		body = currencySymbols[cur] + num
	default:
		body = num + " " + cur
	}
	switch {
	case units == 0:
		return body
	case v < 0:
		return "-" + body
	case signed:
		return "+" + body
	default:
		return body
	}
}
