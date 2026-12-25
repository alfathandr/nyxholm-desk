package tradingx

import (
	"context"
	"database/sql"
	"strings"
	"testing"

	_ "modernc.org/sqlite"
)

func TestNormalizeWARecipientAndValidation(t *testing.T) {
	cases := []struct {
		in   string
		want string
		ok   bool
	}{
		{"0812-3456-7890", "6281234567890", true},
		{"+62 812 3456 7890", "6281234567890", true},
		{"6281111111111", "6281111111111", true},
		{"120363000@g.us", "120363000@g.us", true},
		{"6281234567890@c.us", "6281234567890@c.us", true},
		{"abc123", "", false},
		{"12345", "", false},
		{"", "", false},
	}
	for _, tc := range cases {
		got, err := NormalizeWARecipient(tc.in)
		if tc.ok && err != nil {
			t.Fatalf("NormalizeWARecipient(%q) unexpected err: %v", tc.in, err)
		}
		if !tc.ok && err == nil {
			t.Fatalf("NormalizeWARecipient(%q) expected error, got %q", tc.in, got)
		}
		if tc.ok && got != tc.want {
			t.Fatalf("NormalizeWARecipient(%q) = %q, want %q", tc.in, got, tc.want)
		}
	}

	// Enabled without session or recipients must fail
	if _, err := ValidateWANotificationConfig(WANotificationConfig{Enabled: true, Recipients: []string{"081234567890"}}); err == nil {
		t.Fatal("expected error when enabled without waSession")
	}
	if _, err := ValidateWANotificationConfig(WANotificationConfig{Enabled: true, WASession: "main"}); err == nil {
		t.Fatal("expected error when enabled without recipients")
	}

	// Deduplication & normalization
	cfg, err := ValidateWANotificationConfig(WANotificationConfig{
		Enabled:     true,
		WASession:   "main",
		Recipients:  []string{"0812-3456-7890", "+62 812 3456 7890", "6289999999999"},
		NotifyOpen:  true,
		NotifyClose: true,
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(cfg.Recipients) != 2 || cfg.Recipients[0] != "6281234567890" || cfg.Recipients[1] != "6289999999999" {
		t.Fatalf("unexpected normalized recipients: %#v", cfg.Recipients)
	}
}

func TestSaveAndLoadWANotificationConfig(t *testing.T) {
	db, err := sql.Open("sqlite", ":memory:")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = db.Close() }()
	_, err = db.Exec(`
		CREATE TABLE trading_wa_notifications (
			id           INTEGER PRIMARY KEY CHECK (id = 1),
			enabled      INTEGER NOT NULL DEFAULT 0,
			wa_session   TEXT NOT NULL DEFAULT '',
			recipients   TEXT NOT NULL DEFAULT '[]',
			notify_open  INTEGER NOT NULL DEFAULT 1,
			notify_close INTEGER NOT NULL DEFAULT 1,
			notify_sltp  INTEGER NOT NULL DEFAULT 1,
			updated_at   INTEGER NOT NULL DEFAULT 0
		);`)
	if err != nil {
		t.Fatal(err)
	}

	ctx := context.Background()
	def, err := LoadWANotificationConfig(ctx, db)
	if err != nil || def.Enabled || !def.NotifyOpen || !def.NotifyClose || !def.NotifySLTP || len(def.Recipients) != 0 {
		t.Fatalf("unexpected default config: %+v err=%v", def, err)
	}

	saved, err := SaveWANotificationConfig(ctx, db, WANotificationConfig{
		Enabled:     true,
		WASession:   "trading-wa",
		Recipients:  []string{"081111111111", "6282222222222"},
		NotifyOpen:  true,
		NotifyClose: false,
		NotifySLTP:  true,
	})
	if err != nil {
		t.Fatalf("save failed: %v", err)
	}
	loaded, err := LoadWANotificationConfig(ctx, db)
	if err != nil {
		t.Fatalf("load failed: %v", err)
	}
	if !loaded.Enabled || loaded.WASession != "trading-wa" || !loaded.NotifyOpen || loaded.NotifyClose || !loaded.NotifySLTP || len(loaded.Recipients) != 2 {
		t.Fatalf("loaded mismatch: got %+v saved %+v", loaded, saved)
	}
}

func TestFormatTradeNotificationMessage(t *testing.T) {
	openMsg := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event:      "position_opened",
		Mode:       "demo_sim",
		Instrument: "XAUUSD",
		Side:       "buy",
		Volume:     "0.05",
		EntryPrice: "2640.08",
		StopLoss:   "2636.78",
		TakeProfit: "2652.28",
		Source:     "ai_agent",
		PositionID: "sim-pos-1",
	})
	if !strings.Contains(openMsg, "🟢 *AI Autopilot Open Posisi Buy XAU/USD*") || strings.Contains(openMsg, "DEMO") || !strings.Contains(openMsg, "2640.08") || !strings.Contains(openMsg, "AI Autopilot") {
		t.Fatalf("unexpected open message:\n%s", openMsg)
	}

	beMsg := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event:         "sltp_modified",
		Mode:          "real",
		Instrument:    "XAUUSD",
		Side:          "buy",
		Volume:        "0.01",
		EntryPrice:    "3650.00",
		CurrentPrice:  "3652.10",
		OldStopLoss:   "3646.00",
		StopLoss:      "3650.55",
		OldTakeProfit: "3660.00",
		TakeProfit:    "3660.00",
		FloatingPnL:   "2.10",
		LockedPnL:     "0.00",
		ChangeKind:    "break_even",
		Source:        "ai_agent",
		Reason:        "Amankan BE+ dengan buffer biaya platform",
		PositionID:    "pos-be-1",
	})
	if !strings.Contains(beMsg, "AI Autopilot Break Even Buy XAU/USD") ||
		strings.Contains(beMsg, "REAL EXNESS") ||
		!strings.Contains(beMsg, "3646.00 → *3650.55*") ||
		!strings.Contains(beMsg, "Terkunci di SL") ||
		!strings.Contains(beMsg, "• Catatan: Amankan BE+") {
		t.Fatalf("unexpected BE+ message:\n%s", beMsg)
	}

	slPlusMsg := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event:         "sltp_modified",
		Instrument:    "XAUUSD",
		Side:          "buy",
		Volume:        "0.02",
		EntryPrice:    "3650.00",
		CurrentPrice:  "3654.50",
		OldStopLoss:   "3650.37",
		StopLoss:      "3652.00",
		OldTakeProfit: "3658.00",
		TakeProfit:    "",
		FloatingPnL:   "9.00",
		LockedPnL:     "3.26",
		ChangeKind:    "sl_plus",
		Source:        "ai_agent",
		PositionID:    "pos-slp-1",
	})
	if !strings.Contains(slPlusMsg, "AI Autopilot SL+ Kunci Profit Buy XAU/USD") ||
		!strings.Contains(slPlusMsg, "+$3.26") ||
		!strings.Contains(slPlusMsg, "3658.00 → *Dicabut*") {
		t.Fatalf("unexpected SL+ message:\n%s", slPlusMsg)
	}

	closeTP := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event:        "position_closed",
		Mode:         "real",
		Instrument:   "XAUUSD",
		Side:         "sell",
		Volume:       "0.02",
		EntryPrice:   "2642.78",
		ExitPrice:    "2638.28",
		NetPnL:       "8.86",
		Balance:      "10008.86",
		Source:       "tp",
		CloseTrigger: "tp",
		PositionID:   "pos-99",
	})
	if !strings.Contains(closeTP, "🎯 *Close Posisi Sell XAU/USD*") || strings.Contains(closeTP, "REAL EXNESS") || !strings.Contains(closeTP, "+$8.86") || !strings.Contains(closeTP, "Take Profit") {
		t.Fatalf("unexpected close TP message:\n%s", closeTP)
	}

	closeBE := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event:        "position_closed",
		Instrument:   "XAUUSD",
		Side:         "buy",
		Volume:       "0.01",
		EntryPrice:   "3650.00",
		ExitPrice:    "3650.55",
		NetPnL:       "0.15",
		Source:       "sl",
		CloseTrigger: "break_even",
		PositionID:   "pos-be-close",
	})
	if !strings.Contains(closeBE, "Kena Break Even") || !strings.Contains(closeBE, "+$0.15") {
		t.Fatalf("unexpected close BE+ message:\n%s", closeBE)
	}

	closeSLPlus := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event:        "position_closed",
		Instrument:   "XAUUSD",
		Side:         "buy",
		Volume:       "0.02",
		EntryPrice:   "3650.00",
		ExitPrice:    "3652.00",
		NetPnL:       "3.60",
		Source:       "sl",
		CloseTrigger: "sl_plus",
		PositionID:   "pos-slp-close",
	})
	if !strings.Contains(closeSLPlus, "Kena SL+ (profit terkunci)") || !strings.Contains(closeSLPlus, "+$3.60") {
		t.Fatalf("unexpected close SL+ message:\n%s", closeSLPlus)
	}

	closeSL := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event:        "position_closed",
		Instrument:   "XAUUSD",
		Side:         "buy",
		Volume:       "0.01",
		EntryPrice:   "3650.00",
		ExitPrice:    "3646.00",
		NetPnL:       "-4.07",
		Source:       "sl",
		CloseTrigger: "sl",
		PositionID:   "pos-sl-close",
	})
	if !strings.Contains(closeSL, "Kena Stop Loss") || !strings.Contains(closeSL, "-$4.07") {
		t.Fatalf("unexpected close SL message:\n%s", closeSL)
	}
}

func TestFormatInstrumentLabelAndMultiInstrumentNotifications(t *testing.T) {
	cases := []struct {
		in   string
		want string
	}{
		{"", "XAU/USD"},
		{"XAUUSD", "XAU/USD"},
		{"XAUUSDm", "XAU/USD"},
		{"xau/usd", "XAU/USD"},
		{"BTCUSD", "BTC/USD"},
		{"BTCUSDm", "BTC/USD"},
		{"BTCUSD-m", "BTC/USD"},
		{"btc/usd", "BTC/USD"},
		{"ETHUSD", "ETH/USD"},
		{"ETHUSDc", "ETH/USD"},
		{"ETH/USD", "ETH/USD"},
		{"EURUSD", "EUR/USD"},
		{"EURUSDr", "EUR/USD"},
		{"EUR/USD", "EUR/USD"},
		{"GBPUSD", "GBPUSD"},
	}
	for _, tc := range cases {
		if got := FormatInstrumentLabel(tc.in); got != tc.want {
			t.Fatalf("FormatInstrumentLabel(%q) = %q, want %q", tc.in, got, tc.want)
		}
	}

	for _, tc := range []struct {
		inst string
		want string
	}{
		{"", "Open Posisi Buy XAU/USD"},
		{"BTCUSDm", "Open Posisi Buy BTC/USD"},
		{"ETHUSDc", "Open Posisi Buy ETH/USD"},
		{"EURUSDr", "Open Posisi Buy EUR/USD"},
	} {
		msg := FormatTradeNotificationMessage(TradeNotificationEvent{
			Event:      "position_opened",
			Instrument: tc.inst,
			Side:       "buy",
			Volume:     "0.01",
			EntryPrice: "100.00",
		})
		if !strings.Contains(msg, tc.want) {
			t.Fatalf("FormatTradeNotificationMessage(%q) missing %q:\n%s", tc.inst, tc.want, msg)
		}
	}
}

func TestFormatAutopilotScheduleNotificationMessage(t *testing.T) {
	started := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event:          "autopilot_schedule",
		Mode:           "demo_sim",
		Instrument:     "BTCUSD",
		Source:         "autopilot",
		ChangeKind:     "started",
		ScheduleWindow: "08:00-22:00 WIB",
	})
	if !strings.Contains(started, "AI AUTOPILOT AKTIF (JADWAL)") ||
		!strings.Contains(started, "BTC/USD") ||
		!strings.Contains(started, "08:00-22:00 WIB") ||
		!strings.Contains(started, "Auto-Start Jadwal Aktif") {
		t.Fatalf("unexpected schedule started message:\n%s", started)
	}

	resumed := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event:          "autopilot_schedule",
		Instrument:     "XAUUSD",
		ChangeKind:     "resumed",
		ScheduleWindow: "14:00-02:00 WIB",
	})
	if !strings.Contains(resumed, "AI AUTOPILOT DILANJUTKAN (JADWAL)") ||
		!strings.Contains(resumed, "Masuk Jendela Jadwal Baru") {
		t.Fatalf("unexpected schedule resumed message:\n%s", resumed)
	}

	windingDown := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event:          "autopilot_schedule",
		Instrument:     "BTCUSD",
		ChangeKind:     "winding_down",
		ScheduleWindow: "08:00-22:00 WIB",
		OpenPositions:  2,
	})
	if !strings.Contains(windingDown, "JADWAL AUTOPILOT BERAKHIR (WINDING DOWN)") ||
		!strings.Contains(windingDown, "Posisi Terbuka: *2*") {
		t.Fatalf("unexpected schedule winding_down message:\n%s", windingDown)
	}

	stopped := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event:          "autopilot_schedule",
		Instrument:     "BTCUSD",
		ChangeKind:     "stopped",
		ScheduleWindow: "08:00-22:00 WIB",
		Reason:         "Semua posisi terbuka selesai dikawal; sesi terjadwal resmi ditutup.",
	})
	if !strings.Contains(stopped, "AI AUTOPILOT BERHENTI (JADWAL)") ||
		!strings.Contains(stopped, "Semua posisi terbuka selesai dikawal") {
		t.Fatalf("unexpected schedule stopped message:\n%s", stopped)
	}
}

func TestFormatTradeNotificationMessageCloseBTCUSDExactAndEdgeFormats(t *testing.T) {
	msg := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event:        "position_closed",
		Mode:         "demo_sim",
		Instrument:   "BTCUSD",
		Side:         "buy",
		Volume:       "0.02",
		EntryPrice:   "49308.91",
		ExitPrice:    "49869.19",
		NetPnL:       "11.21",
		Balance:      "68.89",
		Currency:     "USD",
		CloseTrigger: "tp",
		PositionID:   "sim-pos-7872a6d1f3b7",
	})

	expected := strings.Join([]string{
		"🎯 *Close Posisi Buy BTC/USD*",
		"• Status: *Take Profit*",
		"• Lot: *0.02*",
		"• Harga: 49308.91 → *49869.19*",
		"• Net PnL: *+$11.21*",
		"• Saldo: $68.89",
		"• ID: `sim-pos-7872a6d1f3b7`",
	}, "\n")
	if msg != expected {
		t.Fatalf("unexpected BTC/USD close notification:\ngot:\n%s\nwant:\n%s", msg, expected)
	}

	// Negative zero should normalize to $0.00 with neutral ⚪ badge, not -$0.0000 or 🔻.
	zeroMsg := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event:        "position_closed",
		Mode:         "real",
		Instrument:   "XAUUSD",
		Side:         "sell",
		Volume:       "0.01",
		EntryPrice:   "3650.00",
		ExitPrice:    "3650.00",
		NetPnL:       "-0.0000",
		Balance:      "100.50",
		Currency:     "USD",
		CloseTrigger: "manual_close",
		Reason:       "close",
		PositionID:   "real-pos-1",
	})
	if !strings.Contains(zeroMsg, "⚪ *Close Posisi Sell XAU/USD*") {
		t.Fatalf("expected neutral badge for -0.0000 PnL, got:\n%s", zeroMsg)
	}
	if !strings.Contains(zeroMsg, "• Net PnL: *$0.00*") {
		t.Fatalf("expected normalized $0.00 PnL, got:\n%s", zeroMsg)
	}
	if strings.Contains(zeroMsg, "Catatan:") {
		t.Fatalf("expected generic reason 'close' to be suppressed, got:\n%s", zeroMsg)
	}

	// Native IDR formatting when currency=IDR and no USD conversion rate is set.
	idrMsg := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event:        "position_closed",
		Mode:         "real",
		Instrument:   "BTCUSD",
		Side:         "buy",
		Volume:       "0.01",
		EntryPrice:   "65000.00",
		ExitPrice:    "65500.00",
		NetPnL:       "85000",
		Balance:      "1585000",
		Currency:     "IDR",
		CloseTrigger: "sl_plus",
		Reason:       "[sl]",
		PositionID:   "exn-pos-idr-1",
	})
	if !strings.Contains(idrMsg, "• Net PnL: *+Rp 85.000*") {
		t.Fatalf("expected +Rp 85.000 Net PnL, got:\n%s", idrMsg)
	}
	if !strings.Contains(idrMsg, "• Saldo: Rp 1.585.000") {
		t.Fatalf("expected Rp 1.585.000 Saldo, got:\n%s", idrMsg)
	}
	if !strings.Contains(idrMsg, "• Status: *Kena SL+ (profit terkunci)*") {
		t.Fatalf("expected SL+ trigger, got:\n%s", idrMsg)
	}
	if strings.Contains(idrMsg, "Catatan:") {
		t.Fatalf("expected generic reason '[sl]' to be suppressed, got:\n%s", idrMsg)
	}

	idrLossMsg := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event:        "position_closed",
		Mode:         "real",
		Instrument:   "ETHUSD",
		Side:         "sell",
		Volume:       "0.05",
		EntryPrice:   "2500.00",
		ExitPrice:    "2520.00",
		NetPnL:       "-150000",
		Balance:      "1435000",
		Currency:     "IDR",
		CloseTrigger: "manual_close",
		PositionID:   "exn-pos-idr-2",
	})
	if !strings.Contains(idrLossMsg, "🔻 *Close Posisi Sell ETH/USD*") {
		t.Fatalf("expected loss badge for negative IDR PnL, got:\n%s", idrLossMsg)
	}
	if !strings.Contains(idrLossMsg, "• Net PnL: *-Rp 150.000*") {
		t.Fatalf("expected -Rp 150.000 Net PnL, got:\n%s", idrLossMsg)
	}
	if !strings.Contains(idrLossMsg, "• Saldo: Rp 1.435.000") {
		t.Fatalf("expected Rp 1.435.000 Saldo, got:\n%s", idrLossMsg)
	}
}

func TestCloseNotificationUsesOpenDirectionAndExitReason(t *testing.T) {
	// Exness reports the closing deal of a SELL position as BUY. The engine sends
	// direction=sell and exitReason=SL_HIT; the title and status must follow them.
	msg := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event:        "position_closed",
		Mode:         "real",
		Instrument:   "XAUUSD",
		Side:         "buy",
		Direction:    "sell",
		Volume:       "0.01",
		EntryPrice:   "2650.00",
		ExitPrice:    "2651.29",
		NetPnL:       "-1.29",
		Source:       "broker",
		CloseTrigger: "tp",
		ExitReason:   "SL_HIT",
		PositionID:   "pos-sell-1",
	})
	if !strings.Contains(msg, "Close Posisi Sell XAU/USD") {
		t.Fatalf("title must use the open direction:\n%s", msg)
	}
	if !strings.Contains(msg, "• Status: *Kena Stop Loss*") {
		t.Fatalf("SL_HIT must render as a stop loss:\n%s", msg)
	}
	for _, bad := range []string{"Take Profit", "AI Autopilot", "Posisi Buy"} {
		if strings.Contains(msg, bad) {
			t.Fatalf("SL_HIT close must not contain %q:\n%s", bad, msg)
		}
	}

	cases := map[string]string{
		"SL_PLUS_HIT":  "Kena SL+ (profit terkunci)",
		"BE_HIT":       "Kena Break Even",
		"TP_HIT":       "Take Profit",
		"AI_CLOSE":     "Ditutup AI Autopilot",
		"MANUAL_CLOSE": "Ditutup Manual",
		"BOT_CLOSE":    "Ditutup Bot Python",
		"STOP_OUT":     "Stop Out Margin",
		"KILL_SWITCH":  "Kill Switch",
	}
	for reason, want := range cases {
		out := FormatTradeNotificationMessage(TradeNotificationEvent{
			Event: "position_closed", Instrument: "XAUUSD", Side: "buy", Direction: "buy",
			NetPnL: "1.00", ExitReason: reason,
		})
		if !strings.Contains(out, "• Status: *"+want+"*") {
			t.Fatalf("%s: want status %q:\n%s", reason, want, out)
		}
	}

	// Older engines send only closeTrigger: the legacy mapping still applies.
	legacy := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event: "position_closed", Instrument: "XAUUSD", Side: "buy", NetPnL: "3.30", CloseTrigger: "sl_plus",
	})
	if !strings.Contains(legacy, "Kena SL+ (profit terkunci)") || !strings.Contains(legacy, "Close Posisi Buy") {
		t.Fatalf("legacy closeTrigger mapping broken:\n%s", legacy)
	}
	unknown := FormatTradeNotificationMessage(TradeNotificationEvent{
		Event: "position_closed", Instrument: "XAUUSD", Side: "sell", NetPnL: "0", ExitReason: "UNKNOWN", Source: "broker",
	})
	if !strings.Contains(unknown, "Ditutup Exness (di luar Nyxholm)") {
		t.Fatalf("UNKNOWN must fall back to the broker label:\n%s", unknown)
	}
}
