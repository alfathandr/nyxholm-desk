package server

import (
	"context"
	"encoding/json"
	"fmt"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

// notifyKillSwitch tells the owner on WhatsApp that the kill switch was used from the web. Other actions by hand are
// not announced: the user just did them, and only a trigger (Stop Loss, Take Profit, stop out, a filled pending
// order) is news. A problem with the message never changes the result of the kill switch.
func (f *Features) notifyKillSwitch(ctx context.Context, out api.TradingKillSwitchResult) {
	if f.St == nil {
		return
	}
	text := fmt.Sprintf("Kill switch ditekan dari web. %d posisi ditutup dan %d order dibatalkan. "+
		"Bila ini bukan Anda, cabut sesi login dan ganti password.", out.ClosedPositions, out.CancelledOrders)
	ev := tradingx.TradeNotificationEvent{
		Event: tradingx.KillSwitchEvent, Category: tradingx.CategoryExecution, Severity: "critical",
		Mode: "real", Source: "manual", Reason: text,
	}
	raw, err := json.Marshal(map[string]any{
		"event": ev.Event, "mode": ev.Mode, "source": ev.Source,
		"closedPositions": out.ClosedPositions, "cancelledOrders": out.CancelledOrders,
	})
	if err != nil {
		return
	}
	_ = f.deskPipeline().ingest(context.WithoutCancel(ctx), ev, raw, ingestOpts{noLLM: true})
}
