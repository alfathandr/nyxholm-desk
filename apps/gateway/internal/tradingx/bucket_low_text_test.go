package tradingx

import (
	"strings"
	"testing"
	"time"
)

// The bucket_low message must name the rule the skip used: the minimum-lot risk against the
// per-trade cap, with the bucket shown as the sizing target only.
func TestBucketLowMessageNamesCapRule(t *testing.T) {
	at := time.Date(2026, 12, 15, 1, 0, 0, 0, time.UTC)
	acct := DeskAccount{ID: "a", Alias: "Utama", Type: "Standard", Currency: "USD"}
	ev := TradeNotificationEvent{
		Event: "bucket_low", MinLot: "0.01", RiskAmount: "1.50", MaxRiskAmount: "2.50",
		RiskAtMinLot: "3.06", Currency: "USD",
	}
	out := FormatDeskMessage(ev, nil, acct, at)
	for _, want := range []string{
		"Risiko lot minimum: $3.06",
		"Batas risiko per trade (aturan tolak): $2.50",
		"Target sizing bucket: $1.50",
	} {
		if !strings.Contains(out, want) {
			t.Errorf("%q missing in:\n%s", want, out)
		}
	}
	if strings.Contains(out, "• Risiko bucket:") {
		t.Errorf("bucket shown as the rule when a cap is present:\n%s", out)
	}
}

func TestLLMTimeoutMessageNamesRouterTimeout(t *testing.T) {
	at := time.Date(2026, 12, 15, 9, 16, 5, 0, time.UTC)
	acct := DeskAccount{ID: "a", Alias: "Utama", Type: "Standard", Currency: "USD"}
	out := FormatDeskMessage(TradeNotificationEvent{Event: "llm_timeout", TimeoutSeconds: "60", RouterTimeoutSeconds: "45"}, nil, acct, at)
	if !strings.Contains(out, "Batas waktu: 60 detik (router 45 detik per model)") {
		t.Errorf("router timeout missing in:\n%s", out)
	}
}
