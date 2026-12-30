package server

import (
	"context"
	"encoding/hex"
	"encoding/json"
	"math"
	"net/http"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/middleware"
)

// PublicTradingChartPath is the web path of the read-only public chart page.
const PublicTradingChartPath = "/public/trading-chart"

// PublicGuestChartPath is the web path of the guest chart page linked in WhatsApp notifications.
const PublicGuestChartPath = "/tamu"

// DefaultGuestChartURL is the fallback guest chart URL when AppOrigin is not configured.
const DefaultGuestChartURL = "https://trade.alfathandr.tech/tamu"

const (
	publicChartCacheTTL = 2 * time.Second
	// 7 instruments x 5 timeframes x 5 counts, asked for by name, plus the page without a parameter.
	publicChartCacheMaxEntries = 256
)

func normalizePublicInstrument(instrument string) string {
	trimmed := strings.TrimSpace(instrument)
	if trimmed == "" {
		return "XAUUSD"
	}
	compact := strings.ReplaceAll(strings.ToUpper(trimmed), "/", "")
	for _, sym := range publicInstruments {
		if strings.HasPrefix(compact, sym) {
			return sym
		}
	}
	return trimmed
}

func validInstrumentPrice(instrument string, price float64) bool {
	if !isFiniteFloat(price) {
		return false
	}
	switch normalizePublicInstrument(instrument) {
	case "XAUUSD":
		return price >= 500 && price <= 20000
	case "BTCUSD":
		return price >= 10000 && price <= 500000
	case "ETHUSD":
		return price >= 200 && price <= 50000
	case "EURUSD":
		return price >= 0.5 && price <= 2.5
	case "GBPUSD":
		return price >= 0.5 && price <= 2.5
	case "XAGUSD":
		return price >= 5 && price <= 1000
	case "USDJPY":
		return price >= 50 && price <= 400
	default:
		return price > 0
	}
}

func bucketPublicChartCount(raw string) int {
	n, err := strconv.Atoi(strings.TrimSpace(raw))
	if err != nil || n <= 0 {
		return 300
	}
	if n > 500 {
		return 500
	}
	return ((n + 99) / 100) * 100
}

type publicChartPosition struct {
	Side       string   `json:"side"`
	EntryPrice float64  `json:"entryPrice"`
	StopLoss   *float64 `json:"stopLoss"`
	TakeProfit *float64 `json:"takeProfit"`
	StopKind   string   `json:"stopKind"`
}

type publicChartMarker struct {
	Time int64  `json:"time"`
	Kind string `json:"kind"`
	Side string `json:"side"`
}

type publicChartDecision struct {
	Time       int64                      `json:"time"`
	Cycle      int                        `json:"cycle"`
	Bid        *float64                   `json:"bid"`
	Outcome    string                     `json:"outcome"`
	Details    *publicCycleDetails        `json:"details,omitempty"`
	Commentary *publicAutopilotCommentary `json:"commentary,omitempty"`
}

type publicAutopilotCommentary struct {
	Market    string `json:"market,omitempty"`
	Positions string `json:"positions,omitempty"`
	Decision  string `json:"decision,omitempty"`
}

type publicCycleDetails struct {
	QuoteTime     *int64   `json:"quoteTime"`
	QuoteStale    *bool    `json:"quoteStale"`
	Spread        *float64 `json:"spread"`
	M5Trend       string   `json:"m5Trend,omitempty"`
	M5EMA20       string   `json:"m5Ema20,omitempty"`
	M5RSI         *float64 `json:"m5Rsi"`
	M1Candle      string   `json:"m1Candle,omitempty"`
	M5Candle      string   `json:"m5Candle,omitempty"`
	M15Bars       *int     `json:"m15Bars"`
	OpenPositions int      `json:"openPositions"`
	PendingOrders int      `json:"pendingOrders"`
	Reason        string   `json:"reason,omitempty"`
}

type publicChartAction struct {
	publicChartMarker
	EventID       string   `json:"eventId,omitempty"`
	PreviousPrice *float64 `json:"previousPrice"`
	Price         *float64 `json:"price"`
	StopLoss      *float64 `json:"stopLoss"`
	TakeProfit    *float64 `json:"takeProfit"`
}

type publicChartPlanVisual struct {
	Side         string   `json:"side"`
	Priority     string   `json:"priority,omitempty"`
	Kind         string   `json:"kind,omitempty"`
	StrategyTag  string   `json:"strategyTag,omitempty"`
	ZoneLow      *float64 `json:"zoneLow,omitempty"`
	ZoneHigh     *float64 `json:"zoneHigh,omitempty"`
	Trigger      *float64 `json:"trigger,omitempty"`
	SL           *float64 `json:"sl,omitempty"`
	TP           *float64 `json:"tp,omitempty"`
	Invalidation *float64 `json:"invalidation,omitempty"`
	Label        string   `json:"label,omitempty"`
}

type publicChartFvg struct {
	Side     string  `json:"side"`
	Low      float64 `json:"low"`
	High     float64 `json:"high"`
	Midpoint float64 `json:"midpoint"`
	FormedAt int64   `json:"formedAt"`
	Status   string  `json:"status"`
}

type publicChartLiquidityZone struct {
	Kind       string  `json:"kind"`
	Side       string  `json:"side"`
	Price      float64 `json:"price"`
	ZoneLow    float64 `json:"zoneLow"`
	ZoneHigh   float64 `json:"zoneHigh"`
	Status     string  `json:"status"`
	Label      string  `json:"label"`
	TouchCount int     `json:"touchCount,omitempty"`
}

type publicChartPatternMarker struct {
	Time         int64   `json:"time"`
	Price        float64 `json:"price"`
	Kind         string  `json:"kind"`
	Side         string  `json:"side"`
	Label        string  `json:"label"`
	TrendContext string  `json:"trendContext,omitempty"`
	Muted        bool    `json:"muted,omitempty"`
}

type publicChartMarketContext struct {
	H1Trend     string   `json:"h1Trend,omitempty"`
	M15Trend    string   `json:"m15Trend,omitempty"`
	OwnTrend    string   `json:"ownTrend"`
	Adx         *float64 `json:"adx,omitempty"`
	Rvol        *float64 `json:"rvol,omitempty"`
	VolumeState string   `json:"volumeState,omitempty"`
	Session     string   `json:"session"`
	Regime      string   `json:"regime"`
}

type publicChartVolumeProfile struct {
	Poc                float64  `json:"poc"`
	Vah                float64  `json:"vah"`
	Val                float64  `json:"val"`
	PrevDayPoc         *float64 `json:"prevDayPoc,omitempty"`
	PrevDayVah         *float64 `json:"prevDayVah,omitempty"`
	PrevDayVal         *float64 `json:"prevDayVal,omitempty"`
	PrevDayPocNaked    bool     `json:"prevDayPocNaked"`
	PricePosition      string   `json:"pricePosition"`
	DistanceFromPocUsd float64  `json:"distanceFromPocUsd"`
	ValueAreaWidthUsd  float64  `json:"valueAreaWidthUsd"`
	PocVolumeSharePct  float64  `json:"pocVolumeSharePct"`
	SourceDay          string   `json:"sourceDay"`
}

type publicChartStructures struct {
	Fvgs           []publicChartFvg           `json:"fvgs"`
	LiquidityZones []publicChartLiquidityZone `json:"liquidityZones"`
	PatternMarkers []publicChartPatternMarker `json:"patternMarkers"`
	VolumeProfile  *publicChartVolumeProfile  `json:"volumeProfile,omitempty"`
	MarketContext  *publicChartMarketContext  `json:"marketContext,omitempty"`
}

// Keep the public response separate from authenticated trading and AI telemetry.
type publicChartActivity struct {
	AutopilotActive bool                        `json:"autopilotActive"`
	AutopilotPhase  string                      `json:"autopilotPhase"`
	Positions       []publicChartPosition       `json:"positions"`
	Markers         []publicChartMarker         `json:"markers"`
	Decisions       []publicChartDecision       `json:"decisions"`
	ChatActions     map[int][]publicChartAction `json:"chatActions,omitempty"`
	Actions         []publicChartAction         `json:"actions"`
	PlanVisuals     []publicChartPlanVisual     `json:"planVisuals,omitempty"`
	LatestPlanCycle *int                        `json:"latestPlanCycle,omitempty"`
}

func invalidPublicChartMarker(m publicChartMarker) bool {
	return !slices.Contains([]string{"buy", "sell"}, m.Side) ||
		!slices.Contains([]string{"open", "close", "sl", "tp", "break_even", "sl_plus", "remove_tp"}, m.Kind)
}

func publicValue(value string, allowed ...string) string {
	if slices.Contains(allowed, value) {
		return value
	}
	return ""
}

func isFiniteFloat(v float64) bool {
	return !math.IsNaN(v) && !math.IsInf(v, 0)
}

func sanitizeOptionalPositiveFloat(v *float64) *float64 {
	if v == nil || !isFiniteFloat(*v) || *v <= 0 {
		return nil
	}
	val := *v
	return &val
}

func sanitizePublicChartVolumeProfile(raw *publicChartVolumeProfile) *publicChartVolumeProfile {
	if raw == nil {
		return nil
	}
	if !isFiniteFloat(raw.Poc) || raw.Poc <= 0 ||
		!isFiniteFloat(raw.Val) || raw.Val <= 0 ||
		!isFiniteFloat(raw.Vah) || raw.Vah < raw.Val ||
		!isFiniteFloat(raw.DistanceFromPocUsd) ||
		!isFiniteFloat(raw.ValueAreaWidthUsd) ||
		!isFiniteFloat(raw.PocVolumeSharePct) {
		return nil
	}
	pricePosition := publicValue(raw.PricePosition, "above_vah", "inside_va", "below_val", "at_poc")
	if pricePosition == "" {
		return nil
	}
	sourceDay := strings.TrimSpace(raw.SourceDay)
	if len(sourceDay) > 16 {
		sourceDay = sourceDay[:16]
	}
	return &publicChartVolumeProfile{
		Poc:                raw.Poc,
		Vah:                raw.Vah,
		Val:                raw.Val,
		PrevDayPoc:         sanitizeOptionalPositiveFloat(raw.PrevDayPoc),
		PrevDayVah:         sanitizeOptionalPositiveFloat(raw.PrevDayVah),
		PrevDayVal:         sanitizeOptionalPositiveFloat(raw.PrevDayVal),
		PrevDayPocNaked:    raw.PrevDayPocNaked,
		PricePosition:      pricePosition,
		DistanceFromPocUsd: raw.DistanceFromPocUsd,
		ValueAreaWidthUsd:  math.Max(0, raw.ValueAreaWidthUsd),
		PocVolumeSharePct:  math.Min(100, math.Max(0, raw.PocVolumeSharePct)),
		SourceDay:          sourceDay,
	}
}

func sanitizePublicChartMarketContext(raw *publicChartMarketContext) *publicChartMarketContext {
	if raw == nil {
		return nil
	}
	ownTrend := publicValue(raw.OwnTrend, "bullish", "bearish", "ranging")
	session := publicValue(raw.Session, "ASIA", "LONDON", "LONDON_NY_OVERLAP", "NEW_YORK", "OFF_HOURS")
	regime := publicValue(raw.Regime, "trending_bull", "trending_bear", "ranging")
	if ownTrend == "" || session == "" || regime == "" {
		return nil
	}
	var adx *float64
	if raw.Adx != nil && isFiniteFloat(*raw.Adx) && *raw.Adx >= 0 && *raw.Adx <= 100 {
		v := *raw.Adx
		adx = &v
	}
	var rvol *float64
	if raw.Rvol != nil && isFiniteFloat(*raw.Rvol) && *raw.Rvol >= 0 {
		v := *raw.Rvol
		rvol = &v
	}
	return &publicChartMarketContext{
		H1Trend:     publicValue(raw.H1Trend, "bullish", "bearish", "ranging"),
		M15Trend:    publicValue(raw.M15Trend, "bullish", "bearish", "ranging"),
		OwnTrend:    ownTrend,
		Adx:         adx,
		Rvol:        rvol,
		VolumeState: publicValue(raw.VolumeState, "climax_spike", "high", "normal", "low"),
		Session:     session,
		Regime:      regime,
	}
}

func sanitizePublicChartStructures(raw *publicChartStructures) *publicChartStructures {
	if raw == nil {
		return nil
	}
	fvgs := make([]publicChartFvg, 0, len(raw.Fvgs))
	for _, f := range raw.Fvgs {
		side := publicValue(f.Side, "bullish", "bearish")
		status := publicValue(f.Status, "fresh", "mitigated_50")
		if side == "" || status == "" {
			continue
		}
		fvgs = append(fvgs, publicChartFvg{
			Side:     side,
			Low:      f.Low,
			High:     f.High,
			Midpoint: f.Midpoint,
			FormedAt: f.FormedAt,
			Status:   status,
		})
	}
	zones := make([]publicChartLiquidityZone, 0, len(raw.LiquidityZones))
	for _, z := range raw.LiquidityZones {
		kind := publicValue(z.Kind, "eqh", "eql", "pdh", "pdl", "asia_high", "asia_low", "london_high", "london_low", "ny_high", "ny_low")
		side := publicValue(z.Side, "bsl", "ssl")
		status := publicValue(z.Status, "untested", "swept_rejected")
		if kind == "" || side == "" || status == "" {
			continue
		}
		lbl := strings.TrimSpace(z.Label)
		if len(lbl) > 32 {
			lbl = lbl[:32]
		}
		zLow, zHigh := z.ZoneLow, z.ZoneHigh
		if zLow == 0 && zHigh == 0 {
			zLow = z.Price
			zHigh = z.Price
		} else if zLow > zHigh {
			zLow, zHigh = zHigh, zLow
		}
		zones = append(zones, publicChartLiquidityZone{
			Kind:       kind,
			Side:       side,
			Price:      z.Price,
			ZoneLow:    zLow,
			ZoneHigh:   zHigh,
			Status:     status,
			Label:      lbl,
			TouchCount: z.TouchCount,
		})
	}
	markers := make([]publicChartPatternMarker, 0, len(raw.PatternMarkers))
	for _, m := range raw.PatternMarkers {
		kind := publicValue(m.Kind, "tweezer_bottom", "tweezer_top", "bullish_sweep", "bearish_sweep")
		side := publicValue(m.Side, "buy", "sell")
		if kind == "" || side == "" {
			continue
		}
		lbl := strings.TrimSpace(m.Label)
		if len(lbl) > 32 {
			lbl = lbl[:32]
		}
		markers = append(markers, publicChartPatternMarker{
			Time:         m.Time,
			Price:        m.Price,
			Kind:         kind,
			Side:         side,
			Label:        lbl,
			TrendContext: publicValue(m.TrendContext, "trend_aligned", "counter_trend"),
			Muted:        m.Muted,
		})
	}
	return &publicChartStructures{
		Fvgs:           fvgs,
		LiquidityZones: zones,
		PatternMarkers: markers,
		VolumeProfile:  sanitizePublicChartVolumeProfile(raw.VolumeProfile),
		MarketContext:  sanitizePublicChartMarketContext(raw.MarketContext),
	}
}

func (a *publicChartActivity) omitUnknownEntries(instrument string) {
	a.AutopilotPhase = publicValue(a.AutopilotPhase, "off", "active", "winding_down")
	if a.AutopilotPhase == "" {
		if a.AutopilotActive {
			a.AutopilotPhase = "active"
		} else {
			a.AutopilotPhase = "off"
		}
	}
	a.AutopilotActive = a.AutopilotPhase != "off"
	a.Positions = slices.DeleteFunc(a.Positions, func(p publicChartPosition) bool {
		return (p.Side != "buy" && p.Side != "sell") ||
			(p.StopKind != "sl" && p.StopKind != "break_even" && p.StopKind != "sl_plus")
	})
	a.Markers = slices.DeleteFunc(a.Markers, invalidPublicChartMarker)
	a.Actions = sanitizePublicChartActions(a.Actions)
	for cycle, actions := range a.ChatActions {
		a.ChatActions[cycle] = sanitizePublicChartActions(actions)
	}
	a.PlanVisuals = slices.DeleteFunc(a.PlanVisuals, func(v publicChartPlanVisual) bool {
		if v.Side != "buy" && v.Side != "sell" {
			return true
		}
		return v.ZoneLow == nil && v.ZoneHigh == nil && v.Trigger == nil
	})
	for i := range a.PlanVisuals {
		a.PlanVisuals[i].Priority = publicValue(a.PlanVisuals[i].Priority, "primary", "alternative")
		a.PlanVisuals[i].Kind = publicValue(
			a.PlanVisuals[i].Kind,
			"pullback_bounce", "breakout", "retest_breakout", "sweep_reversal",
		)
		tag := strings.TrimSpace(a.PlanVisuals[i].StrategyTag)
		if len(tag) > 32 {
			tag = tag[:32]
		}
		a.PlanVisuals[i].StrategyTag = tag
		if a.PlanVisuals[i].Invalidation != nil && !validInstrumentPrice(instrument, *a.PlanVisuals[i].Invalidation) {
			a.PlanVisuals[i].Invalidation = nil
		}
		if len(a.PlanVisuals[i].Label) > 40 {
			a.PlanVisuals[i].Label = a.PlanVisuals[i].Label[:40]
		}
	}
	a.Decisions = slices.DeleteFunc(a.Decisions, func(d publicChartDecision) bool {
		switch d.Outcome {
		case "watching", "reviewed", "skipped", "unavailable":
			return false
		default:
			return true
		}
	})
	for _, decision := range a.Decisions {
		if d := decision.Details; d != nil {
			d.M5Trend = publicValue(d.M5Trend, "bullish", "bearish", "ranging")
			d.M5EMA20 = publicValue(d.M5EMA20, "above", "below", "at")
			d.M1Candle = publicValue(d.M1Candle, "bullish", "bearish", "flat")
			d.M5Candle = publicValue(d.M5Candle, "bullish", "bearish", "flat")
			d.Reason = publicValue(d.Reason,
				"confirmation", "short_term_rebound", "mixed_signals", "weak_setup", "stale_quote",
				"limited_data", "trend_alignment", "breakout", "pullback", "protect_profit",
				"momentum_faded", "hold_position")
		}
	}
}

func sanitizePublicChartActions(actions []publicChartAction) []publicChartAction {
	actions = slices.DeleteFunc(actions, func(action publicChartAction) bool {
		if publicValue(action.Kind, "order_placed", "order_modified", "order_cancelled") != "" {
			return action.Side != "buy" && action.Side != "sell"
		}
		return invalidPublicChartMarker(action.publicChartMarker)
	})
	for i := range actions {
		id := actions[i].EventID
		if len(id) != 32 {
			actions[i].EventID = ""
		} else if _, err := hex.DecodeString(id); err != nil {
			actions[i].EventID = ""
		}
	}
	return actions
}

type publicChartResponse struct {
	EconomicCalendar *api.TradingEconomicCalendar `json:"economicCalendar,omitempty"`
	Instrument       string                       `json:"instrument"`
	Timeframe        string                       `json:"timeframe"`
	Items            []api.TradingCandle          `json:"items"`
	DailyPivot       *api.TradingDailyPivot       `json:"dailyPivot,omitempty"`
	Structures       *publicChartStructures       `json:"structures,omitempty"`
	Quote            *api.TradingQuote            `json:"quote,omitempty"`
	Activity         *publicChartActivity         `json:"activity,omitempty"`
}

type publicChartCacheEntry struct {
	at  time.Time
	raw []byte
}

var (
	publicChartMu    sync.Mutex
	publicChartCache = map[string]publicChartCacheEntry{}
)

// PublicTradingChartURL returns the public chart link included in WhatsApp notifications ("" if unknown).
func (f *Features) PublicTradingChartURL() string {
	if f.AppOrigin == nil || f.AppOrigin.Host == "" {
		return ""
	}
	return strings.TrimRight(f.AppOrigin.String(), "/") + PublicTradingChartPath
}

// GuestChartURL returns the public guest chart link appended to WhatsApp notifications.
func (f *Features) GuestChartURL() string {
	if f.AppOrigin != nil && f.AppOrigin.Host != "" {
		return strings.TrimRight(f.AppOrigin.String(), "/") + PublicGuestChartPath
	}
	return DefaultGuestChartURL
}

// PublicTradingChartHandler exposes market data and an allowlisted projection of
// confirmed AI trades for the read-only chart.
//
// Without ?instrument= it shows the active instrument. With it, any supported instrument: the
// active instrument of the engine is never changed for a guest.
func (f *Features) PublicTradingChartHandler() http.Handler {
	lim := middleware.NewLimiter(publicGuestRate, publicGuestBurst)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet && r.Method != http.MethodHead {
			w.Header().Set("Allow", "GET, HEAD")
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		if f.Trading == nil {
			writeJSON(w, http.StatusServiceUnavailable, map[string]string{"error": "unavailable"})
			return
		}
		w.Header().Set("Cache-Control", "no-store")
		if !allowGuest(w, r, lim) {
			return
		}
		tf := "M15"
		count := 300
		wanted := ""
		named := false
		if r.Method != http.MethodHead {
			tf = strings.ToUpper(r.URL.Query().Get("timeframe"))
			switch tf {
			case "M1", "M5", "M15", "H1", "H4":
			case "":
				tf = "M15"
			default:
				writeJSON(w, http.StatusBadRequest, map[string]string{"error": "bad timeframe"})
				return
			}
			count = bucketPublicChartCount(r.URL.Query().Get("count"))
			var ok bool
			wanted, named, ok = publicInstrumentParam(r)
			if !ok {
				writeJSON(w, http.StatusBadRequest, map[string]string{"error": "bad instrument"})
				return
			}
		}
		ctx := f.asDeskOwner(r.Context())
		var visibility struct {
			Enabled *bool `json:"enabled"`
		}
		_, err := f.Trading.ForwardJSON(ctx, http.MethodGet,
			"/v1/trading/autopilot/public-chart", nil, "", &visibility)
		if err != nil || visibility.Enabled == nil {
			writeJSON(w, http.StatusServiceUnavailable, map[string]string{"error": "unavailable"})
			return
		}
		if !*visibility.Enabled {
			writeJSON(w, http.StatusNotFound, map[string]string{"error": "public_chart_disabled"})
			return
		}
		if r.Method == http.MethodHead {
			w.WriteHeader(http.StatusNoContent)
			return
		}

		var st api.TradingStatus
		stOK := false
		if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/status", nil, "", &st); err == nil {
			stOK = true
		}
		activeInstrument := normalizePublicInstrument(st.Instrument)
		if named && !stOK {
			writeJSON(w, http.StatusBadGateway, map[string]string{"error": "upstream"})
			return
		}
		key := activeInstrument + ":" + tf + ":" + strconv.Itoa(count)
		if named {
			key = "named:" + activeInstrument + ":" + wanted + ":" + tf + ":" + strconv.Itoa(count)
		}

		publicChartMu.Lock()
		if e, ok := publicChartCache[key]; ok && time.Since(e.at) < publicChartCacheTTL {
			raw := e.raw
			publicChartMu.Unlock()
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write(raw)
			return
		}
		publicChartMu.Unlock()

		q := url.Values{}
		q.Set("timeframe", tf)
		q.Set("count", strconv.Itoa(count))
		candlesPath, activityPath := "/v1/trading/candles?", "/v1/trading/public-chart/activity"
		other := named && wanted != activeInstrument
		if other {
			q.Set("instrument", wanted)
			candlesPath = "/v1/trading/public-chart/market?"
		}
		if named {
			activityPath += "?instrument=" + wanted
		}
		var (
			candles struct {
				api.TradingCandlesResponse
				Structures *publicChartStructures `json:"structures,omitempty"`
				Quote      *api.TradingQuote      `json:"quote,omitempty"`
			}
			candlesErr error
			activity   publicChartActivity
			activityOK bool
			wg         sync.WaitGroup
		)
		wg.Add(2)
		go func() {
			defer wg.Done()
			_, candlesErr = f.Trading.ForwardJSON(ctx, http.MethodGet, candlesPath+q.Encode(), nil, "", &candles)
		}()
		go func() {
			defer wg.Done()
			activityCtx, cancel := context.WithTimeout(ctx, 2*time.Second)
			defer cancel()
			if _, aerr := f.Trading.ForwardJSON(activityCtx, http.MethodGet, activityPath, nil, "", &activity); aerr == nil {
				activityOK = true
			}
		}()
		wg.Wait()
		if candlesErr != nil {
			writeJSON(w, http.StatusBadGateway, map[string]string{"error": "upstream"})
			return
		}
		instrument := normalizePublicInstrument(candles.Instrument)
		if strings.TrimSpace(candles.Instrument) == "" {
			instrument = activeInstrument
		}
		if named && instrument != wanted {
			// The active instrument changed between the two reads; the next request gets it right.
			writeJSON(w, http.StatusBadGateway, map[string]string{"error": "upstream"})
			return
		}
		out := publicChartResponse{
			Instrument: instrument, Timeframe: tf, Items: candles.Items,
			DailyPivot: candles.DailyPivot, EconomicCalendar: candles.EconomicCalendar,
			Structures: sanitizePublicChartStructures(candles.Structures),
		}
		if other {
			st.Quote = candles.Quote
		}
		if stOK && st.Quote != nil {
			quote := *st.Quote
			quote.Instrument = normalizePublicInstrument(quote.Instrument)
			// The cost follows the contract size (100 times smaller on a cent account) and the lot is
			// the owner's limit.
			quote.SpreadCostUsd, quote.SpreadCostLot = nil, nil
			out.Quote = &quote
		}
		if activityOK {
			activity.omitUnknownEntries(out.Instrument)
			out.Activity = &activity
		}
		raw, merr := json.Marshal(out)
		if merr != nil {
			writeJSON(w, http.StatusOK, out)
			return
		}
		now := time.Now()
		publicChartMu.Lock()
		for k, v := range publicChartCache {
			if now.Sub(v.at) >= publicChartCacheTTL {
				delete(publicChartCache, k)
			}
		}
		if len(publicChartCache) >= publicChartCacheMaxEntries {
			clear(publicChartCache)
		}
		publicChartCache[key] = publicChartCacheEntry{at: now, raw: raw}
		publicChartMu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write(raw)
	})
}
