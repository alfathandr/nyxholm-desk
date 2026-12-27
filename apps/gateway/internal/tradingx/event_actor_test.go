package tradingx

import (
	"strings"
	"testing"
)

func TestEventOwnerLabelPriority(t *testing.T) {
	cases := []struct {
		name string
		ev   TradeNotificationEvent
		want string
	}{
		{"botName wins", TradeNotificationEvent{Source: "python_bot", BotID: "mm_hunter", BotName: "MM Hunter Custom", PositionOrigin: "PYTHON_BOT"}, "MM Hunter Custom"},
		{"botId mapping", TradeNotificationEvent{Source: "python_bot", BotID: "trend_runner"}, "Trend Runner"},
		{"bot row beats a stale origin", TradeNotificationEvent{BotID: "mm_hunter", PositionOrigin: "EXTERNAL"}, "MM Hunter"},
		{"ai autopilot id", TradeNotificationEvent{Source: "autopilot", BotID: "ai_autopilot"}, "AI Autopilot"},
		{"generic botName ignored", TradeNotificationEvent{BotName: "python_bot", BotID: "mm_hunter"}, "MM Hunter"},
		{"bot not booked yet", TradeNotificationEvent{BotID: "python_bot", PositionOrigin: "PYTHON_BOT"}, "Bot Python"},
		{"origin ai", TradeNotificationEvent{Source: "sl", PositionOrigin: "AI_AUTOPILOT"}, "AI Autopilot"},
		{"origin manual", TradeNotificationEvent{PositionOrigin: "MANUAL"}, "Manual"},
		{"opened outside the app", TradeNotificationEvent{PositionOrigin: "EXTERNAL"}, "Eksternal"},
		{"legacy source", TradeNotificationEvent{Source: "autopilot"}, "AI Autopilot"},
		{"human action keeps the owner", TradeNotificationEvent{Source: "manual", BotID: "trend_runner"}, "Trend Runner"},
		{"nothing known is not manual", TradeNotificationEvent{}, ""},
		{"broker source is not manual", TradeNotificationEvent{Source: "broker"}, ""},
	}
	for _, c := range cases {
		if got := EventOwnerLabel(c.ev); got != c.want {
			t.Errorf("%s: got %q want %q", c.name, got, c.want)
		}
	}
}

func botEvent(event string) TradeNotificationEvent {
	return TradeNotificationEvent{Event: event, Mode: "real", Instrument: "BTCUSDm", Side: "sell", Volume: "0.02", EntryPrice: "65500.00", Source: "python_bot", BotID: "mm_hunter", BotName: "MM Hunter", PositionOrigin: "PYTHON_BOT", Currency: "USD", PositionID: "p-1"}
}

func assertMessage(t *testing.T, ev TradeNotificationEvent, want ...string) {
	t.Helper()
	if got := FormatTradeNotificationMessage(ev); got != strings.Join(want, "\n") {
		t.Errorf("got:\n%s\nwant:\n%s", got, strings.Join(want, "\n"))
	}
}

func TestBotMessagesInFull(t *testing.T) {
	open := botEvent("position_opened")
	open.StopLoss, open.TakeProfit = "65800.00", "65170.00"
	assertMessage(t, open,
		"🔴 *MM Hunter Open Posisi Sell BTC/USD*",
		"• Lot: *0.02*",
		"• Entry: *65500.00*",
		"• SL / TP: 65800.00 / 65170.00",
		"• ID: `p-1`")

	trail := botEvent("sltp_modified")
	trail.ChangeKind, trail.OldStopLoss, trail.StopLoss = "sl_plus", "65800.00", "65350.00"
	trail.OldTakeProfit, trail.TakeProfit = "65170.00", "65170.00"
	trail.LockedPnL, trail.FloatingPnL, trail.CurrentPrice = "3.00", "4.40", "65280.00"
	trail.Reason = "MM Hunter: Armed trailing lock 55%"
	assertMessage(t, trail,
		"🔒 *MM Hunter SL+ Kunci Profit Sell BTC/USD*",
		"• SL: 65800.00 → *65350.00*",
		"• TP: 65170.00",
		"• Terkunci di SL: *+$3.00* (perkiraan bersih)",
		"• Posisi: 0.02 lot @ 65500.00",
		"• Harga kini: 65280.00, floating *+$4.40*",
		"• Catatan: Armed trailing lock 55%",
		"• ID: `p-1`")

	partial := botEvent("position_closed")
	partial.Partial, partial.Volume, partial.RemainingVolume = true, "0.01", "0.01"
	partial.ExitPrice, partial.NetPnL, partial.FloatingPnL = "65300.00", "2.00", "2.05"
	partial.StopLoss, partial.TakeProfit, partial.Balance = "65490.00", "65170.00", "1002.00"
	partial.CloseTrigger, partial.ExitReason = "bot_close", "BOT_CLOSE"
	assertMessage(t, partial,
		"🎯 *MM Hunter Partial TP Sell BTC/USD*",
		"• Ditutup: *0.01 lot*",
		"• Harga: 65500.00 → *65300.00*",
		"• Net PnL: *+$2.00*",
		"• Masih running: *0.01 lot*, floating *+$2.05*",
		"• SL / TP: 65490.00 / 65170.00",
		"• Saldo: $1002.00",
		"• ID: `p-1`")

	closed := botEvent("position_closed")
	closed.ExitPrice, closed.NetPnL, closed.Balance = "65350.00", "3.00", "1005.00"
	closed.CloseTrigger, closed.ExitReason = "sl_plus", "SL_PLUS_HIT"
	assertMessage(t, closed,
		"🔒 *MM Hunter Close Posisi Sell BTC/USD*",
		"• Status: *Kena SL+ (profit terkunci)*",
		"• Lot: *0.02*",
		"• Harga: 65500.00 → *65350.00*",
		"• Net PnL: *+$3.00*",
		"• Saldo: $1005.00",
		"• ID: `p-1`")
}

func TestAManualPositionSaysWhatClosedItInTheTitle(t *testing.T) {
	for trigger, want := range map[string]string{
		"sl": "Manual Kena Stop Loss", "sl_plus": "Manual Kena SL+", "tp": "Manual Kena Take Profit",
		"break_even": "Manual Kena Break Even", "stop_out": "Manual Kena Stop Out", "manual_close": "Manual Close Posisi",
	} {
		ev := botEvent("position_closed")
		ev.BotID, ev.BotName, ev.Source, ev.PositionOrigin, ev.CloseTrigger = "", "", "manual", "MANUAL", trigger
		if msg := FormatTradeNotificationMessage(ev); !strings.Contains(strings.SplitN(msg, "\n", 2)[0], " *"+want+" Sell BTC/USD*") {
			t.Errorf("%s:\n%s", trigger, msg)
		}
	}
}

func TestMessagesNameWhoActedOnABotPosition(t *testing.T) {
	cases := []struct {
		name, source, actor, trigger, status string
	}{
		{"the bot itself", "python_bot", "", "manual_close", "Ditutup MM Hunter"},
		{"the AI on a bot position", "python_bot", "ai_autopilot", "ai_close", "Ditutup AI Autopilot"},
		{"a person", "manual", "", "manual_close", "Ditutup Manual"},
		{"an MCP agent", "mcp", "", "ai_close", "Ditutup Agen MCP"},
		{"nobody recorded", "", "", "", "Ditutup, pemicu tidak tercatat"},
	}
	for _, c := range cases {
		ev := botEvent("position_closed")
		ev.Source, ev.Actor, ev.CloseTrigger, ev.NetPnL = c.source, c.actor, c.trigger, "1.00"
		msg := FormatTradeNotificationMessage(ev)
		if !strings.HasPrefix(msg, "✅ *MM Hunter Close Posisi Sell BTC/USD*\n• Status: *"+c.status+"*") {
			t.Errorf("%s:\n%s", c.name, msg)
		}
	}
	for source, by := range map[string]string{"manual": "Manual", "autopilot": "AI Autopilot"} {
		ev := botEvent("sltp_modified")
		ev.Source, ev.ChangeKind, ev.StopLoss = source, "sl_tighten", "65700.00"
		if msg := FormatTradeNotificationMessage(ev); !strings.Contains(msg, "• Oleh: "+by) {
			t.Errorf("sltp by %s:\n%s", by, msg)
		}
	}
	ai := botEvent("sltp_modified")
	ai.Actor, ai.ChangeKind, ai.StopLoss, ai.Reason = "ai_autopilot", "sl_plus", "65700.00", "AI Autopilot: kunci 0.5R"
	if msg := FormatTradeNotificationMessage(ai); !strings.Contains(msg, "• Oleh: AI Autopilot\n• Catatan: kunci 0.5R") {
		t.Errorf("sltp by the AI layer:\n%s", msg)
	}
}

func TestZeroLotAndLosingPartial(t *testing.T) {
	zero := botEvent("position_closed")
	zero.Volume, zero.CloseTrigger = "0", "sl"
	if msg := FormatTradeNotificationMessage(zero); strings.Contains(msg, "Lot") {
		t.Errorf("zero lots shown:\n%s", msg)
	}
	loss := botEvent("position_closed")
	loss.Partial, loss.NetPnL, loss.Volume, loss.CloseTrigger = true, "-1.00", "0.01", "bot_close"
	if msg := FormatTradeNotificationMessage(loss); !strings.HasPrefix(msg, "🔻 *MM Hunter Close Sebagian Sell BTC/USD*") {
		t.Errorf("a losing partial close is no TP:\n%s", msg)
	}
}

func TestGenericEventsNameTheBotInTheTitle(t *testing.T) {
	cool := TradeNotificationEvent{Event: "cooldown_bot_streak", Instrument: "XAUUSD", BotID: "trend_runner", Reason: "3 rugi beruntun"}
	if msg := FormatTradeNotificationMessage(cool); !strings.HasPrefix(msg, "⏸️ *Trend Runner: COOLDOWN BOT*") {
		t.Fatalf("cooldown:\n%s", msg)
	}
	cool.BotID = ""
	if msg := FormatTradeNotificationMessage(cool); !strings.HasPrefix(msg, "⏸️ *COOLDOWN BOT*") {
		t.Fatalf("no owner:\n%s", msg)
	}
}
