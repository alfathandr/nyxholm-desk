package server

import (
	"context"
	"math"
	"net/http"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/middleware"
)

const (
	publicBoardTTL        = 2500 * time.Millisecond
	publicBoardFailureTTL = time.Second
	publicBoardTimeout    = 12 * time.Second

	// A guest page asks once per 5 seconds; the rest is room for several guests behind one address.
	publicGuestRate  = 2
	publicGuestBurst = 40

	publicBoardMaxPositions = 200
	publicBoardMaxTrades    = 50
	publicBoardMaxDecisions = 40
	publicBoardMaxSpark     = 48
	publicBoardMaxActions   = 8
	publicBoardMaxText      = 600
)

var (
	publicInstruments = []string{"XAUUSD", "BTCUSD", "ETHUSD", "EURUSD", "XAGUSD", "GBPUSD", "USDJPY"}
	publicBoardBots   = []string{"ai_autopilot", "mm_hunter", "trend_runner", "manual"}
	publicExitReasons = []string{
		"SL_HIT", "SL_PLUS_HIT", "BE_HIT", "TP_PARTIAL", "TP_HIT", "AI_CLOSE", "MANUAL_CLOSE",
		"BOT_CLOSE", "STOP_OUT", "KILL_SWITCH", "UNKNOWN",
	}
	publicPriceRE  = regexp.MustCompile(`^\d{1,9}(\.\d{1,8})?$`)
	publicAmountRE = regexp.MustCompile(`^-?\d{1,12}(\.\d{1,2})?$`)
	publicIDRE     = regexp.MustCompile(`^[ptd]_[0-9a-f]{16}$`)
)

// The types below are the whole contract of GET /v1/public/trading/board. The engine answer is
// decoded into them and written again, so a field that is not listed here never reaches a guest.
type publicBoard struct {
	UpdatedAt        time.Time               `json:"updatedAt"`
	ActiveInstrument string                  `json:"activeInstrument"`
	Chat             bool                    `json:"chat"`
	Autopilot        *publicBoardAutopilot   `json:"autopilot"`
	Instruments      []publicBoardInstrument `json:"instruments"`
	Positions        []publicBoardPosition   `json:"positions"`
	Trades           []publicBoardTrade      `json:"trades"`
	Decisions        []publicBoardDecision   `json:"decisions"`
}

type publicBoardAutopilot struct {
	Phase       string     `json:"phase"`
	Running     bool       `json:"running"`
	Guarding    bool       `json:"guarding"`
	LastCycleAt *time.Time `json:"lastCycleAt"`
	NextCycleAt *time.Time `json:"nextCycleAt"`
}

type publicBoardInstrument struct {
	Symbol     string    `json:"symbol"`
	Digits     int       `json:"digits"`
	Price      *string   `json:"price"`
	ChangePct  *float64  `json:"changePct"`
	Spark      []float64 `json:"spark"`
	Watched    bool      `json:"watched"`
	MarketOpen *bool     `json:"marketOpen"`
	IsStale    bool      `json:"isStale"`
}

type publicBoardPosition struct {
	ID           string    `json:"id"`
	Symbol       string    `json:"symbol"`
	BotID        *string   `json:"botId"`
	Side         string    `json:"side"`
	Volume       *string   `json:"volume"`
	EntryPrice   string    `json:"entryPrice"`
	CurrentPrice *string   `json:"currentPrice"`
	StopLoss     *string   `json:"stopLoss"`
	TakeProfit   *string   `json:"takeProfit"`
	StopKind     string    `json:"stopKind"`
	PnlUsd       *string   `json:"pnlUsd"`
	RMultiple    *float64  `json:"rMultiple"`
	OpenedAt     time.Time `json:"openedAt"`
}

type publicBoardTrade struct {
	ID         string    `json:"id"`
	Symbol     string    `json:"symbol"`
	BotID      *string   `json:"botId"`
	Side       string    `json:"side"`
	Volume     *string   `json:"volume"`
	EntryPrice *string   `json:"entryPrice"`
	ExitPrice  *string   `json:"exitPrice"`
	ExitReason *string   `json:"exitReason"`
	PnlUsd     *string   `json:"pnlUsd"`
	ClosedAt   time.Time `json:"closedAt"`
}

type publicBoardDecision struct {
	ID        string    `json:"id"`
	Symbol    *string   `json:"symbol"`
	BotID     string    `json:"botId"`
	Cycle     *int      `json:"cycle"`
	At        time.Time `json:"at"`
	Price     *string   `json:"price"`
	Outcome   string    `json:"outcome"`
	Market    *string   `json:"market"`
	Positions *string   `json:"positions"`
	Decision  *string   `json:"decision"`
	Actions   []string  `json:"actions"`
}

func knownOrNil(v *string, allowed []string) *string {
	if v == nil || !slices.Contains(allowed, *v) {
		return nil
	}
	return v
}

func matchOrNil(v *string, re *regexp.Regexp) *string {
	if v == nil || !re.MatchString(*v) {
		return nil
	}
	return v
}

func boardText(v *string) *string {
	if v == nil || *v == "" || utf8.RuneCountInString(*v) > publicBoardMaxText {
		return nil
	}
	return v
}

func finiteOrNil(v *float64) *float64 {
	if v == nil || math.IsNaN(*v) || math.IsInf(*v, 0) {
		return nil
	}
	return v
}

func validSide(s string) bool { return s == "buy" || s == "sell" }

func limitTo[T any](s []T, n int) []T { return s[:min(len(s), n)] }

// sanitize checks every value against the contract. It reports false when the answer is not a
// complete board: the guest then gets 503, because a partial board reads as "no positions".
func (b *publicBoard) sanitize() bool {
	if b.Autopilot == nil || b.Instruments == nil || b.Positions == nil || b.Trades == nil ||
		b.Decisions == nil || b.UpdatedAt.IsZero() ||
		!slices.Contains(publicInstruments, b.ActiveInstrument) ||
		publicValue(b.Autopilot.Phase, "off", "active", "winding_down") == "" {
		return false
	}
	b.Instruments = slices.DeleteFunc(b.Instruments, func(i publicBoardInstrument) bool {
		return !slices.Contains(publicInstruments, i.Symbol)
	})
	for i := range b.Instruments {
		in := &b.Instruments[i]
		in.Price = matchOrNil(in.Price, publicPriceRE)
		in.ChangePct = finiteOrNil(in.ChangePct)
		in.Spark = append([]float64{}, in.Spark[max(0, len(in.Spark)-publicBoardMaxSpark):]...)
	}
	if len(b.Positions) > publicBoardMaxPositions {
		return false
	}
	for i := range b.Positions {
		p := &b.Positions[i]
		if !publicIDRE.MatchString(p.ID) || !slices.Contains(publicInstruments, p.Symbol) ||
			!validSide(p.Side) || !publicPriceRE.MatchString(p.EntryPrice) ||
			publicValue(p.StopKind, "sl", "break_even", "sl_plus") == "" {
			return false
		}
		p.BotID = knownOrNil(p.BotID, publicBoardBots)
		p.Volume = matchOrNil(p.Volume, publicPriceRE)
		p.CurrentPrice = matchOrNil(p.CurrentPrice, publicPriceRE)
		p.StopLoss = matchOrNil(p.StopLoss, publicPriceRE)
		p.TakeProfit = matchOrNil(p.TakeProfit, publicPriceRE)
		p.PnlUsd = matchOrNil(p.PnlUsd, publicAmountRE)
		p.RMultiple = finiteOrNil(p.RMultiple)
	}
	b.Trades = limitTo(slices.DeleteFunc(b.Trades, func(t publicBoardTrade) bool {
		return !publicIDRE.MatchString(t.ID) || !slices.Contains(publicInstruments, t.Symbol) || !validSide(t.Side)
	}), publicBoardMaxTrades)
	for i := range b.Trades {
		t := &b.Trades[i]
		t.BotID = knownOrNil(t.BotID, publicBoardBots)
		t.Volume = matchOrNil(t.Volume, publicPriceRE)
		t.EntryPrice = matchOrNil(t.EntryPrice, publicPriceRE)
		t.ExitPrice = matchOrNil(t.ExitPrice, publicPriceRE)
		t.ExitReason = knownOrNil(t.ExitReason, publicExitReasons)
		t.PnlUsd = matchOrNil(t.PnlUsd, publicAmountRE)
	}
	b.Decisions = limitTo(slices.DeleteFunc(b.Decisions, func(d publicBoardDecision) bool {
		return !publicIDRE.MatchString(d.ID) || !slices.Contains(publicBoardBots, d.BotID) ||
			publicValue(d.Outcome, "executed", "hold", "skipped", "error", "guard") == ""
	}), publicBoardMaxDecisions)
	for i := range b.Decisions {
		d := &b.Decisions[i]
		d.Symbol = knownOrNil(d.Symbol, publicInstruments)
		d.Price = matchOrNil(d.Price, publicPriceRE)
		d.Market, d.Positions, d.Decision = boardText(d.Market), boardText(d.Positions), boardText(d.Decision)
		actions := make([]string, 0, len(d.Actions))
		for _, a := range limitTo(d.Actions, publicBoardMaxActions) {
			if boardText(&a) != nil {
				actions = append(actions, a)
			}
		}
		d.Actions = actions
	}
	return true
}

// publicBoardResult is one engine read: a board, or the status and code of the refusal.
type publicBoardResult struct {
	status int
	code   string
	board  *publicBoard
}

// publicBoardSource shares one engine read between all guests that ask within the TTL.
type publicBoardSource struct {
	fetch func(context.Context) publicBoardResult

	mu   sync.Mutex
	last publicBoardResult
	at   time.Time
	wait chan struct{} // closed when the read in progress is done; nil = none
}

func (s *publicBoardSource) get(ctx context.Context) publicBoardResult {
	for {
		s.mu.Lock()
		ttl := publicBoardTTL
		if s.last.board == nil {
			ttl = publicBoardFailureTTL
		}
		if !s.at.IsZero() && time.Since(s.at) < ttl {
			defer s.mu.Unlock()
			return s.last
		}
		if s.wait == nil {
			done := make(chan struct{})
			s.wait = done
			// Detached: the guest that started the read may leave while others wait for it.
			go func(ctx context.Context) {
				ctx, cancel := context.WithTimeout(ctx, publicBoardTimeout)
				defer cancel()
				res := publicBoardResult{status: http.StatusServiceUnavailable, code: "unavailable"}
				defer func() {
					s.mu.Lock()
					s.last, s.at, s.wait = res, time.Now(), nil
					s.mu.Unlock()
					close(done)
				}()
				res = s.fetch(ctx)
			}(context.WithoutCancel(ctx))
		}
		wait := s.wait
		s.mu.Unlock()
		select {
		case <-wait:
		case <-ctx.Done():
			return publicBoardResult{status: http.StatusServiceUnavailable, code: "unavailable"}
		}
	}
}

// publicVisibility asks the engine for the owner's switch. ok is false when it is unknown.
func (f *Features) publicVisibility(ctx context.Context) (enabled, ok bool) {
	var v struct {
		Enabled *bool `json:"enabled"`
	}
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet,
		"/v1/trading/autopilot/public-chart", nil, "", &v); err != nil || v.Enabled == nil {
		return false, false
	}
	return *v.Enabled, true
}

func (f *Features) fetchPublicBoard(ctx context.Context) publicBoardResult {
	unavailable := publicBoardResult{status: http.StatusServiceUnavailable, code: "unavailable"}
	enabled, ok := f.publicVisibility(ctx)
	if !ok {
		return unavailable
	}
	if !enabled {
		return publicBoardResult{status: http.StatusNotFound, code: "public_chart_disabled"}
	}
	var b publicBoard
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet,
		"/v1/trading/public-chart/board", nil, "", &b); err != nil || !b.sanitize() {
		return unavailable
	}
	return publicBoardResult{status: http.StatusOK, board: &b}
}

func writePublicError(w http.ResponseWriter, status int, code string) {
	writeJSON(w, status, map[string]string{"error": code})
}

// allowGuest applies the per-address limit and answers 429 itself.
func allowGuest(w http.ResponseWriter, r *http.Request, lim *middleware.Limiter) bool {
	ok, _, retry := lim.Allow(middleware.ClientIP(r))
	if !ok {
		w.Header().Set("Retry-After", strconv.Itoa(int(retry.Seconds())+1))
		writePublicError(w, http.StatusTooManyRequests, "rate_limited")
	}
	return ok
}

// PublicTradingBoardHandler serves GET /v1/public/trading/board to guests: no session is read, and
// nothing about the account, its mode or its limits is in the answer.
func (f *Features) PublicTradingBoardHandler() http.Handler {
	src := &publicBoardSource{fetch: f.fetchPublicBoard}
	lim := middleware.NewLimiter(publicGuestRate, publicGuestBurst)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet && r.Method != http.MethodHead {
			w.Header().Set("Allow", "GET, HEAD")
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		w.Header().Set("Cache-Control", "no-store")
		if !allowGuest(w, r, lim) {
			return
		}
		if f.Trading == nil {
			writePublicError(w, http.StatusServiceUnavailable, "unavailable")
			return
		}
		res := src.get(f.asDeskOwner(r.Context()))
		if res.board == nil {
			writePublicError(w, res.status, res.code)
			return
		}
		writeJSON(w, http.StatusOK, res.board)
	})
}

// publicInstrumentParam reads the optional ?instrument=. ok is false for anything unknown.
func publicInstrumentParam(r *http.Request) (instrument string, given, ok bool) {
	q := r.URL.Query()
	if !q.Has("instrument") {
		return "", false, true
	}
	v := strings.ToUpper(strings.TrimSpace(q.Get("instrument")))
	return v, true, slices.Contains(publicInstruments, v)
}
