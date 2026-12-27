package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/middleware"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

// Pengaman setelah step-up passkey dihapus (ADR-0023): batas laju membuka dan mengubah order pada mode real
// (menutup posisi, membatalkan order, dan kill switch tidak dibatasi) serta
// notifikasi WhatsApp untuk setiap aksi order real dari sesi manual.
const (
	tradingWritePerMinute = 10
	tradingWritePerHour   = 60
	tradingModeProbeWait  = 3 * time.Second
	// CodeTradingWriteRateLimited is the problem code of a blocked real-mode write.
	CodeTradingWriteRateLimited = "trading_write_rate_limited"
)

var tradingWriteLimiters sync.Map // *Features -> *middleware.WindowLimiter

// tradingWriteLimiter returns the per-Features limiter (shared by opening a position, placing and modifying an order).
func (f *Features) tradingWriteLimiter() *middleware.WindowLimiter {
	if v, ok := tradingWriteLimiters.Load(f); ok {
		return v.(*middleware.WindowLimiter)
	}
	lim := middleware.NewWindowLimiter(
		middleware.WindowRule{Max: tradingWritePerMinute, Window: time.Minute},
		middleware.WindowRule{Max: tradingWritePerHour, Window: time.Hour},
	)
	actual, _ := tradingWriteLimiters.LoadOrStore(f, lim)
	return actual.(*middleware.WindowLimiter)
}

// tradingModeIsReal asks the engine for its mode. An unknown mode counts as real so the limiter fails closed.
func (f *Features) tradingModeIsReal(ctx context.Context) bool {
	cctx, cancel := context.WithTimeout(ctx, tradingModeProbeWait)
	defer cancel()
	var st api.TradingStatus
	if _, err := f.Trading.ForwardJSON(cctx, http.MethodGet, "/v1/trading/status", nil, "", &st); err != nil {
		return true
	}
	return st.Mode == api.Real
}

// tradingWriteKey identifies the caller of a write: the session id, else the account email.
func tradingWriteKey(ctx context.Context) string {
	if p, ok := auth.PrincipalFrom(ctx); ok {
		if id := p.SessionID(); id != "" {
			return "s:" + id
		}
		if p.Email != "" {
			return "e:" + p.Email
		}
	}
	return "anon"
}

// tradingWriteGate runs before a manual order write. It reports whether the engine is in real mode.
// With limited set, a real-mode write is counted and refused with 429 once the session passes the cap.
// Without an account (mode "none") the engine refuses the write itself.
func (f *Features) tradingWriteGate(ctx context.Context, limited bool, action string) (bool, error) {
	real := f.tradingModeIsReal(ctx)
	if !real || !limited {
		return real, nil
	}
	ok, wait := f.tradingWriteLimiter().Allow(tradingWriteKey(ctx))
	if ok {
		return true, nil
	}
	secs := int(wait/time.Second) + 1
	if w := httpctx.Writer(ctx); w != nil {
		w.Header().Set("Retry-After", strconv.Itoa(secs))
	}
	f.record(ctx, "trading.write.rate_limited", "failure", map[string]string{"action": action, "retryAfter": strconv.Itoa(secs)})
	return true, problem.Err(http.StatusTooManyRequests, CodeTradingWriteRateLimited,
		fmt.Sprintf("Terlalu banyak aksi order real dari sesi ini. Batasnya %d aksi per menit dan %d per jam. Coba lagi dalam %d detik. Menutup posisi dan membatalkan order tetap bisa.",
			tradingWritePerMinute, tradingWritePerHour, secs))
}

// manualRealAction describes one manual real-mode action for the WhatsApp alert.
type manualRealAction struct {
	Verb       string // e.g. "buka posisi"
	Severity   string // "warning" | "critical"
	Instrument string
	Side       string
	Volume     string
	PositionID string
	StopLoss   string
	TakeProfit string
	Price      string
	Detail     string // extra free text (already plain, sanitized again by the pipeline)
}

func optStr(p *string) string {
	if p == nil {
		return ""
	}
	return strings.TrimSpace(*p)
}

func (a manualRealAction) text(ip string) string {
	var b strings.Builder
	b.WriteString("Aksi manual dari sesi web: ")
	b.WriteString(a.Verb)
	if s := strings.ToUpper(a.Side); s != "" {
		b.WriteString(" " + s)
	}
	if a.Volume != "" {
		b.WriteString(" " + a.Volume + " lot")
	}
	if a.Instrument != "" {
		b.WriteString(" " + a.Instrument)
	}
	if a.PositionID != "" {
		b.WriteString(", ID " + a.PositionID)
	}
	if a.Price != "" {
		b.WriteString(", harga " + a.Price)
	}
	if a.StopLoss != "" {
		b.WriteString(", SL " + a.StopLoss)
	}
	if a.TakeProfit != "" {
		b.WriteString(", TP " + a.TakeProfit)
	}
	if a.Detail != "" {
		b.WriteString(". " + a.Detail)
	}
	b.WriteString(".")
	if ip != "" {
		b.WriteString(" IP " + ip + ".")
	}
	b.WriteString(" Bila ini bukan Anda, cabut sesi login dan aktifkan kill switch.")
	return b.String()
}

// notifyManualReal logs a desk event and queues the WhatsApp alert for a manual real-mode action. The text is
// deterministic (no LLM) and the payload carries no secret, token or phone number. Failures are logged only:
// an alert problem never changes the result of the order that already happened.
func (f *Features) notifyManualReal(ctx context.Context, a manualRealAction) {
	if f.St == nil {
		return
	}
	ip := ""
	if r := httpctx.Request(ctx); r != nil {
		ip = maskIP(middleware.ClientIP(r))
	}
	sev := a.Severity
	if sev == "" {
		sev = "warning"
	}
	ev := tradingx.TradeNotificationEvent{
		Event:      tradingx.ManualOrderActionEvent,
		Category:   tradingx.CategoryExecution,
		Severity:   sev,
		Mode:       "real",
		Instrument: a.Instrument,
		Side:       strings.ToLower(a.Side),
		Volume:     a.Volume,
		PositionID: a.PositionID,
		StopLoss:   a.StopLoss,
		TakeProfit: a.TakeProfit,
		Source:     "manual",
		Reason:     a.text(ip),
	}
	raw, err := json.Marshal(map[string]any{
		"event": ev.Event, "mode": ev.Mode, "action": a.Verb, "source": "manual",
		"instrument": a.Instrument, "side": ev.Side, "volume": a.Volume, "positionId": a.PositionID,
		"stopLoss": a.StopLoss, "takeProfit": a.TakeProfit, "price": a.Price, "ip": ip,
	})
	if err != nil {
		return
	}
	bg := context.WithoutCancel(ctx)
	_ = f.deskPipeline().ingest(bg, ev, raw, ingestOpts{noLLM: true})
}

// maskIP hides the host part of an address (a.b.c.x for IPv4, first three groups for IPv6).
func maskIP(ip string) string {
	ip = strings.TrimSpace(ip)
	if h, _, err := net.SplitHostPort(ip); err == nil {
		ip = h
	}
	p := net.ParseIP(ip)
	if p == nil {
		return ""
	}
	if v4 := p.To4(); v4 != nil {
		return strconv.Itoa(int(v4[0])) + "." + strconv.Itoa(int(v4[1])) + "." + strconv.Itoa(int(v4[2])) + ".x"
	}
	full := p.To16()
	return net.IP(append(append([]byte{}, full[:6]...), make([]byte, 10)...)).String() + "/48"
}
