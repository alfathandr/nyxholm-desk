package fxrate

import (
	"context"
	"errors"
	"fmt"
	"math"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// QuoteForwarder is the slice of tradingx.Service the engine provider needs. It is declared here so fxrate does not
// import tradingx (tradingx already imports fxrate).
type QuoteForwarder interface {
	ForwardJSON(ctx context.Context, method, pathAndQuery string, body any, idempotencyKey string, out any) (int, error)
}

// ErrStaleQuote is returned when the engine quote is older than the allowed age.
var ErrStaleQuote = errors.New("fxrate: broker quote is stale")

// EngineQuotePath is the read-only engine endpoint this provider calls. It is GET only and sends no order.
// REQUIRED ON THE ENGINE: GET /v1/trading/quote?symbol=USDIDR returning {"symbol","bid","ask","time"} (RFC3339 or
// unix seconds). Until the engine ships it, the engine answers 404/405/501 and the provider reports ErrNotAvailable,
// so Service falls back to Frankfurter / open.er-api.
const EngineQuotePath = "/v1/trading/quote"

const (
	// DefaultMaxQuoteAge is how old a broker tick may be before it is ignored.
	DefaultMaxQuoteAge = 2 * time.Minute
	// Sanity bounds for USDIDR mid prices; anything outside is treated as garbage and ignored.
	minUSDIDR = 1000
	maxUSDIDR = 100000
)

// EngineQuoteProvider fetches symbol quotes from the trading engine over GET only.
type EngineQuoteProvider struct {
	Fwd    QuoteForwarder
	MaxAge time.Duration
	Now    func() time.Time
}

// NewEngineQuoteProvider builds a provider with the default max age.
func NewEngineQuoteProvider(f QuoteForwarder) *EngineQuoteProvider {
	return &EngineQuoteProvider{Fwd: f, MaxAge: DefaultMaxQuoteAge, Now: time.Now}
}

type engineQuote struct {
	Symbol string `json:"symbol"`
	Bid    any    `json:"bid"`
	Ask    any    `json:"ask"`
	Time   any    `json:"time"`
}

// Quote returns the mid price of symbol. ErrNotAvailable means the engine has no such endpoint or symbol (quiet
// fallback); other errors are logged by Service and also fall back.
func (p *EngineQuoteProvider) Quote(ctx context.Context, symbol string) (float64, error) {
	if p == nil || p.Fwd == nil {
		return 0, ErrNotAvailable
	}
	sym := strings.ToUpper(strings.TrimSpace(symbol))
	if sym == "" {
		return 0, ErrNotAvailable
	}
	var q engineQuote
	status, err := p.Fwd.ForwardJSON(ctx, http.MethodGet, EngineQuotePath+"?symbol="+url.QueryEscape(sym), nil, "", &q)
	if err != nil {
		if status == http.StatusNotFound || status == http.StatusMethodNotAllowed || status == http.StatusNotImplemented {
			return 0, ErrNotAvailable
		}
		return 0, fmt.Errorf("engine quote %s: %w", sym, err)
	}
	if q.Symbol != "" && !strings.EqualFold(q.Symbol, sym) {
		return 0, fmt.Errorf("engine quote symbol mismatch: %q", q.Symbol)
	}
	bid, ask := num(q.Bid), num(q.Ask)
	if bid <= 0 || ask <= 0 || ask < bid || math.IsNaN(bid+ask) || math.IsInf(bid+ask, 0) {
		return 0, errors.New("engine quote: invalid bid/ask")
	}
	mid := (bid + ask) / 2
	if sym == "USDIDR" && (mid < minUSDIDR || mid > maxUSDIDR) {
		return 0, fmt.Errorf("engine quote: USDIDR %.4f outside sane range", mid)
	}
	if ts, ok := parseQuoteTime(q.Time); ok {
		now := time.Now
		if p.Now != nil {
			now = p.Now
		}
		age := p.MaxAge
		if age <= 0 {
			age = DefaultMaxQuoteAge
		}
		if now().Sub(ts) > age {
			return 0, ErrStaleQuote
		}
	}
	return mid, nil
}

func parseQuoteTime(v any) (time.Time, bool) {
	switch t := v.(type) {
	case string:
		if tm, err := time.Parse(time.RFC3339, t); err == nil {
			return tm, true
		}
	case float64:
		if t > 1e12 { // milliseconds
			return time.UnixMilli(int64(t)), true
		}
		if t > 0 {
			return time.Unix(int64(t), 0), true
		}
	}
	return time.Time{}, false
}
