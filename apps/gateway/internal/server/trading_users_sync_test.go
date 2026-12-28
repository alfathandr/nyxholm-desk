package server

import (
	"testing"
)

func TestSanitizeBotConfigForSync(t *testing.T) {
	src := map[string]any{
		"botId":         "mm_hunter",
		"enabled":       true,
		"executionMode": "live",
		"accountKey":    "admin-account-123",
		"instruments":   []any{"XAUUSD", "EURUSD"},
		"risk": map[string]any{
			"riskPerTradeUsd": 50.0,
			"fixedLot":        0.5,
			"maxDailyLossUsd": 100.0,
		},
		"filters": map[string]any{
			"minTpToSpreadMultiplier": 4.5,
			"pauseOnNews":             true,
		},
		"strategy": map[string]any{
			"adxMin": 22.0,
		},
		"management": map[string]any{
			"trailingEnabled": true,
		},
		"instrumentOverrides": map[string]any{
			"XAUUSD": map[string]any{
				"riskPerTradeUsd":         25.0,
				"risk.fixedLot":           0.2,
				"risk.maxDailyLossUsd":    80.0,
				"maxOpenPositions":        3.0,
				"adaptiveLot":             true,
				"maxRiskPctOfEquity":      2.0,
				"countExternalPositions":  false,
				"fixedLotSize":            0.3,
				"minTpToSpreadMultiplier": 5.0,
				"strategy.adxMin":         25.0,
			},
		},
		"accountProfileOverrides": map[string]any{
			"standard": map[string]any{
				"capitalUsd":               1000.0,
				"maxDailyLossUsd":          150.0,
				"risk.enableDailyLossHalt": false,
				"pauseOnNews":              true,
			},
		},
	}

	got := sanitizeBotConfigForSync(src)

	for _, forbidden := range []string{"botId", "enabled", "executionMode", "accountKey", "risk"} {
		if _, exists := got[forbidden]; exists {
			t.Fatalf("expected top-level key %q to be stripped", forbidden)
		}
	}

	for _, kept := range []string{"instruments", "filters", "strategy", "management"} {
		if _, exists := got[kept]; !exists {
			t.Fatalf("expected top-level key %q to be preserved", kept)
		}
	}

	instOvr, ok := got["instrumentOverrides"].(map[string]any)["XAUUSD"].(map[string]any)
	if !ok {
		t.Fatalf("expected instrumentOverrides.XAUUSD map")
	}
	for _, k := range []string{
		"riskPerTradeUsd", "risk.fixedLot", "risk.maxDailyLossUsd",
		"maxOpenPositions", "adaptiveLot", "maxRiskPctOfEquity",
		"countExternalPositions", "fixedLotSize",
	} {
		if _, exists := instOvr[k]; exists {
			t.Fatalf("expected instrument override key %q to be stripped", k)
		}
	}
	if instOvr["minTpToSpreadMultiplier"] != 5.0 {
		t.Fatalf("expected minTpToSpreadMultiplier=5.0, got %v", instOvr["minTpToSpreadMultiplier"])
	}
	if instOvr["strategy.adxMin"] != 25.0 {
		t.Fatalf("expected strategy.adxMin=25.0, got %v", instOvr["strategy.adxMin"])
	}

	profOvr, ok := got["accountProfileOverrides"].(map[string]any)["standard"].(map[string]any)
	if !ok {
		t.Fatalf("expected accountProfileOverrides.standard map")
	}
	for _, k := range []string{"capitalUsd", "maxDailyLossUsd", "risk.enableDailyLossHalt"} {
		if _, exists := profOvr[k]; exists {
			t.Fatalf("expected account profile override key %q to be stripped", k)
		}
	}
	if profOvr["pauseOnNews"] != true {
		t.Fatalf("expected pauseOnNews=true, got %v", profOvr["pauseOnNews"])
	}

	// Ensure source map was not mutated.
	if _, exists := src["risk"]; !exists {
		t.Fatalf("source map was mutated: risk removed")
	}
	if src["enabled"] != true {
		t.Fatalf("source map was mutated: enabled changed")
	}
}
