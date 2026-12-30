package server

import (
	"context"
	"encoding/json"
	"math"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

func TestAppendPublicChartLink(t *testing.T) {
	got := appendPublicChartLink("hi\n", "https://app.x.tech/public/trading-chart")
	if !strings.HasSuffix(got, "Chart live: https://app.x.tech/public/trading-chart") {
		t.Fatalf("got %q", got)
	}
	if appendPublicChartLink("hi", "") != "hi" {
		t.Fatal("empty link must not change text")
	}
	if appendPublicChartLink(got, "https://app.x.tech/public/trading-chart") != got {
		t.Fatal("link must not be duplicated")
	}
}

func TestPublicTradingChartURL(t *testing.T) {
	f := &Features{AppOrigin: &url.URL{Scheme: "https", Host: "app.alfathandr.tech"}}
	if f.PublicTradingChartURL() != "https://app.alfathandr.tech/public/trading-chart" {
		t.Fatal(f.PublicTradingChartURL())
	}
}

func TestGuestChartURL(t *testing.T) {
	f := &Features{AppOrigin: &url.URL{Scheme: "https", Host: "trade.alfathandr.tech"}}
	if got := f.GuestChartURL(); got != "https://trade.alfathandr.tech/tamu" {
		t.Fatalf("got %q", got)
	}
	empty := &Features{}
	if got := empty.GuestChartURL(); got != "https://trade.alfathandr.tech/tamu" {
		t.Fatalf("default got %q", got)
	}
}

func TestPublicTradingChartHandlerReadOnly(t *testing.T) {
	h := (&Features{}).PublicTradingChartHandler()
	for _, m := range []string{http.MethodPost, http.MethodPut, http.MethodDelete} {
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, httptest.NewRequest(m, "/v1/public/trading/chart", nil))
		if rr.Code != http.StatusMethodNotAllowed {
			t.Fatalf("%s: %d", m, rr.Code)
		}
	}
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, httptest.NewRequest(http.MethodGet, "/v1/public/trading/chart", nil))
	if rr.Code != http.StatusServiceUnavailable {
		t.Fatalf("no engine: %d", rr.Code)
	}
}

func resetPublicChartCache() {
	publicChartMu.Lock()
	clear(publicChartCache)
	publicChartMu.Unlock()
}

func TestPublicTradingChartOnlyReturnsProjectedActivity(t *testing.T) {
	resetPublicChartCache()
	var disabled atomic.Bool
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/v1/trading/autopilot/public-chart":
			if disabled.Load() {
				_, _ = w.Write([]byte(`{"enabled":false}`))
			} else {
				_, _ = w.Write([]byte(`{"enabled":true}`))
			}
		case "/v1/trading/candles":
			_, _ = w.Write([]byte(`{
				"instrument":"XAUUSD","source":"private-account-mode","items":[],
				"economicCalendar":{"status":"fresh","events":[
					{"source":"BLS","name":"CPI","time":1796031000,"account":"private-calendar"}
				]},
				"dailyPivot":{"sourceDay":"2026-11-30","p":"3550.00","r1":"3588.20","r2":"3611.80",
					"r3":"3650.00","s1":"3511.80","s2":"3488.20","s3":"3450.00",
					"account":"private-account-mode"},
				"structures":{
					"fvgs":[
						{"side":"bullish","low":3640.0,"high":3642.0,"midpoint":3641.0,"formedAt":1796030000,"status":"fresh","secret":"private-fvg"},
						{"side":"private-side","low":3600.0,"high":3601.0,"midpoint":3600.5,"formedAt":1796030000,"status":"fresh"}
					],
					"liquidityZones":[
						{"kind":"eqh","side":"bsl","price":3655.5,"zoneLow":3655.3,"zoneHigh":3655.6,"status":"untested","label":"EQH","touchCount":2,"secret":"private-liq"},
						{"kind":"private-kind","side":"bsl","price":3660.0,"status":"untested","label":"Bad"}
					],
					"patternMarkers":[
						{"time":1796030000,"price":3638.5,"kind":"tweezer_bottom","side":"buy","label":"Tweezer Bottom","secret":"private-marker"},
						{"time":1796030001,"price":3650.0,"kind":"private-pattern","side":"sell","label":"Bad"}
					]
				}
			}`))
		case "/v1/trading/status":
			_, _ = w.Write([]byte(`{"haltReason":"private-account-state"}`))
		case "/v1/trading/public-chart/activity":
			_, _ = w.Write([]byte(`{
				"autopilotActive":true,
				"autopilotPhase":"active",
				"chat":"private-conversation",
				"positions":[{"side":"buy","entryPrice":3650.2,"stopLoss":3650.75,"takeProfit":3662,
					"stopKind":"break_even","positionId":"private-broker-id","balance":"private-balance"}],
				"markers":[{"time":1796030000,"kind":"break_even","side":"buy","reason":"private-analysis"}],
				"planVisuals":[
					{"side":"buy","priority":"primary","kind":"pullback_bounce","strategyTag":"FVG","zoneLow":3640.0,"zoneHigh":3642.0,"trigger":3641.0,"sl":3638.5,"tp":3646.0,"invalidation":3638.0,"label":"Buy FVG","secret":"private-plan"}
				],
				"actions":[
					{"time":1796030000,"kind":"sl_plus","side":"buy","previousPrice":3650.75,
						"price":3653.5,"eventId":"0123456789abcdef0123456789abcdef",
						"positionId":"private-position","reason":"private-analysis"},
					{"time":1796030000,"kind":"order_modified","side":"sell","previousPrice":3660,
						"price":3662,"eventId":"private-order-id","orderId":"private-order-id"},
					{"time":1796030000,"kind":"private-action","side":"buy"}
				],
				"decisions":[
					{"time":1796030000,"cycle":1,"bid":3650.25,"outcome":"watching",
						"mode":"private-mode","analysis":"private-owner@example.org","providerLabel":"private-model",
						"commentary":{"market":"Spread $0.20 dan kuotasi segar.",
							"positions":"Tidak ada posisi terbuka.","decision":"Tunggu konfirmasi.",
							"analysis":"private-commentary-field"},
						"details":{"spread":0.2,"m5Trend":"bearish","m5Ema20":"below","m5Rsi":30.36,
							"m1Candle":"private-candle","m5Candle":"bullish","m15Bars":2,
							"openPositions":0,"pendingOrders":0,"reason":"private-reason",
							"balance":"private-balance"}},
					{"time":1796030002,"cycle":2,"outcome":"private-invalid-outcome"}
				]
			}`))
		default:
			t.Errorf("unexpected upstream endpoint: %s", r.URL.Path)
			http.NotFound(w, r)
		}
	}))
	defer engine.Close()

	svc, err := tradingx.NewService(engine.URL, engine.Client())
	if err != nil {
		t.Fatal(err)
	}
	h := (&Features{Trading: svc}).PublicTradingChartHandler()
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, httptest.NewRequest(http.MethodGet, "/v1/public/trading/chart?timeframe=H4&count=17", nil))
	if rr.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rr.Code, rr.Body)
	}
	if strings.Contains(rr.Body.String(), "private-") {
		t.Fatalf("unexpected private data: %s", rr.Body)
	}
	var got publicChartResponse
	if err := json.Unmarshal(rr.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if got.EconomicCalendar == nil || got.EconomicCalendar.Status != api.Fresh ||
		len(got.EconomicCalendar.Events) != 1 || got.EconomicCalendar.Events[0].Name != "CPI" {
		t.Fatalf("unexpected economic calendar: %s", rr.Body)
	}
	if got.DailyPivot == nil || got.DailyPivot.SourceDay != "2026-11-30" ||
		got.DailyPivot.R1 != "3588.20" || got.DailyPivot.S1 != "3511.80" {
		t.Fatalf("unexpected daily pivot: %s", rr.Body)
	}
	if got.Structures == nil || len(got.Structures.Fvgs) != 1 || len(got.Structures.LiquidityZones) != 1 ||
		len(got.Structures.PatternMarkers) != 1 {
		t.Fatalf("unexpected structures allowlist filtering: %s", rr.Body)
	}
	if got.Structures.Fvgs[0].Status != "fresh" || got.Structures.LiquidityZones[0].Kind != "eqh" ||
		got.Structures.LiquidityZones[0].ZoneLow != 3655.3 || got.Structures.LiquidityZones[0].ZoneHigh != 3655.6 ||
		got.Structures.PatternMarkers[0].Kind != "tweezer_bottom" {
		t.Fatalf("unexpected structure fields: %+v", got.Structures)
	}
	if got.Activity == nil || !got.Activity.AutopilotActive || got.Activity.AutopilotPhase != "active" {
		t.Fatalf("expected autopilotActive=true & autopilotPhase=active, got: %s", rr.Body)
	}
	if len(got.Activity.Markers) != 1 || len(got.Activity.Positions) != 1 ||
		len(got.Activity.Decisions) != 1 || len(got.Activity.Actions) != 2 || len(got.Activity.PlanVisuals) != 1 {
		t.Fatalf("missing activity: %s", rr.Body)
	}
	pv := got.Activity.PlanVisuals[0]
	if pv.StrategyTag != "FVG" || pv.Invalidation == nil || *pv.Invalidation != 3638.0 {
		t.Fatalf("unexpected planVisuals fields: %+v", pv)
	}
	if got.Activity.Markers[0].Kind != "break_even" || got.Activity.Positions[0].EntryPrice != 3650.2 {
		t.Fatalf("unexpected activity: %s", rr.Body)
	}
	if got.Activity.Decisions[0].Outcome != "watching" || got.Activity.Decisions[0].Cycle != 1 {
		t.Fatalf("unexpected decision: %s", rr.Body)
	}
	commentary := got.Activity.Decisions[0].Commentary
	if commentary == nil || commentary.Market != "Spread $0.20 dan kuotasi segar." ||
		commentary.Positions != "Tidak ada posisi terbuka." || commentary.Decision != "Tunggu konfirmasi." {
		t.Fatalf("unexpected commentary: %s", rr.Body)
	}
	details := got.Activity.Decisions[0].Details
	if details == nil || details.Reason != "" || details.M1Candle != "" ||
		details.M5Trend != "bearish" || details.M5RSI == nil || *details.M5RSI != 30.36 {
		t.Fatalf("unexpected cycle details: %s", rr.Body)
	}
	action := got.Activity.Actions[0]
	if action.Kind != "sl_plus" || action.Price == nil || *action.Price != 3653.5 ||
		action.PreviousPrice == nil || *action.PreviousPrice != 3650.75 ||
		action.EventID != "0123456789abcdef0123456789abcdef" {
		t.Fatalf("unexpected confirmed action: %s", rr.Body)
	}
	if order := got.Activity.Actions[1]; order.Kind != "order_modified" || order.EventID != "" {
		t.Fatalf("unexpected order update: %s", rr.Body)
	}
	const chartURL = "/v1/public/trading/chart?timeframe=H4&count=17"
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, httptest.NewRequest(http.MethodHead, chartURL, nil))
	if rr.Code != http.StatusNoContent {
		t.Fatalf("enabled HEAD: %d", rr.Code)
	}

	disabled.Store(true)
	for _, method := range []string{http.MethodGet, http.MethodHead} {
		rr = httptest.NewRecorder()
		h.ServeHTTP(rr, httptest.NewRequest(method, chartURL, nil))
		if rr.Code != http.StatusNotFound || strings.Contains(rr.Body.String(), "XAUUSD") {
			t.Fatalf("disabled %s returned %d: %s", method, rr.Code, rr.Body)
		}
	}

}

func TestPublicTradingChartForwardsAutopilotStatusAndSanitizesPhase(t *testing.T) {
	resetPublicChartCache()
	var phase atomic.Value
	phase.Store("winding_down")
	var active atomic.Bool
	active.Store(true)

	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/v1/trading/autopilot/public-chart":
			_, _ = w.Write([]byte(`{"enabled":true}`))
		case "/v1/trading/candles":
			_, _ = w.Write([]byte(`{"instrument":"XAUUSD","items":[]}`))
		case "/v1/trading/status":
			_, _ = w.Write([]byte(`{}`))
		case "/v1/trading/public-chart/activity":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"autopilotActive": active.Load(),
				"autopilotPhase":  phase.Load().(string),
				"positions":       []any{},
				"markers":         []any{},
				"decisions":       []any{},
				"actions":         []any{},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer engine.Close()

	svc, err := tradingx.NewService(engine.URL, engine.Client())
	if err != nil {
		t.Fatal(err)
	}
	h := (&Features{Trading: svc}).PublicTradingChartHandler()

	// 1. winding_down forwarded cleanly
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, httptest.NewRequest(http.MethodGet, "/v1/public/trading/chart?timeframe=M5&count=100", nil))
	if rr.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rr.Code, rr.Body)
	}
	var got1 publicChartResponse
	if err := json.Unmarshal(rr.Body.Bytes(), &got1); err != nil {
		t.Fatal(err)
	}
	if got1.Activity == nil || !got1.Activity.AutopilotActive || got1.Activity.AutopilotPhase != "winding_down" {
		t.Fatalf("expected winding_down active=true, got: %s", rr.Body)
	}

	// 2. invalid/private autopilotPhase sanitized to off/false (no leak)
	active.Store(false)
	phase.Store("private-unknown-phase")
	rr2 := httptest.NewRecorder()
	h.ServeHTTP(rr2, httptest.NewRequest(http.MethodGet, "/v1/public/trading/chart?timeframe=M5&count=200", nil))
	if rr2.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rr2.Code, rr2.Body)
	}
	if strings.Contains(rr2.Body.String(), "private-") {
		t.Fatalf("unexpected leaked phase: %s", rr2.Body)
	}
	var got2 publicChartResponse
	if err := json.Unmarshal(rr2.Body.Bytes(), &got2); err != nil {
		t.Fatal(err)
	}
	if got2.Activity == nil || got2.Activity.AutopilotActive || got2.Activity.AutopilotPhase != "off" {
		t.Fatalf("expected sanitized off active=false, got: %s", rr2.Body)
	}
}

func TestGetTradingCandlesForwardsStructures(t *testing.T) {
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/trading/candles" {
			t.Fatalf("unexpected path: %s", r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{
			"instrument":"XAUUSD",
			"timeframe":"M5",
			"source":"exness_ws",
			"items":[{"time":1796030000,"open":"3640.00","high":"3642.00","low":"3639.00","close":"3641.50"}],
			"structures":{
				"fvgs":[{"side":"bullish","low":3640.0,"high":3642.0,"midpoint":3641.0,"formedAt":1796030000,"status":"fresh"}],
				"liquidityZones":[
					{"kind":"eqh","side":"bsl","price":3655.5,"zoneLow":3655.3,"zoneHigh":3655.6,"status":"untested","label":"EQH","touchCount":2},
					{"kind":"invalid-kind","side":"bsl","price":3660.0,"status":"untested","label":"Bad"}
				],
				"patternMarkers":[{"time":1796030000,"price":3639.0,"kind":"tweezer_bottom","side":"buy","label":"Tweezer Bottom"}]
			}
		}`))
	}))
	defer engine.Close()

	svc, err := tradingx.NewService(engine.URL, engine.Client())
	if err != nil {
		t.Fatal(err)
	}
	f := &Features{Trading: svc}
	resp, err := f.GetTradingCandles(context.Background(), api.GetTradingCandlesRequestObject{
		Params: api.GetTradingCandlesParams{Timeframe: api.GetTradingCandlesParamsTimeframe("M5")},
	})
	if err != nil {
		t.Fatalf("GetTradingCandles failed: %v", err)
	}
	rr := httptest.NewRecorder()
	if err := resp.VisitGetTradingCandlesResponse(rr); err != nil {
		t.Fatalf("VisitGetTradingCandlesResponse failed: %v", err)
	}
	if rr.Code != http.StatusOK {
		t.Fatalf("unexpected status %d: %s", rr.Code, rr.Body.String())
	}
	var got struct {
		Instrument string                 `json:"instrument"`
		Items      []api.TradingCandle    `json:"items"`
		Structures *publicChartStructures `json:"structures"`
	}
	if err := json.Unmarshal(rr.Body.Bytes(), &got); err != nil {
		t.Fatalf("unmarshal response failed: %v", err)
	}
	if got.Instrument != "XAUUSD" || len(got.Items) != 1 {
		t.Fatalf("unexpected candles payload: %+v", got)
	}
	if got.Structures == nil || len(got.Structures.Fvgs) != 1 || len(got.Structures.LiquidityZones) != 1 || len(got.Structures.PatternMarkers) != 1 {
		t.Fatalf("unexpected structures payload: %+v", got.Structures)
	}
	if got.Structures.LiquidityZones[0].ZoneLow != 3655.3 || got.Structures.LiquidityZones[0].ZoneHigh != 3655.6 {
		t.Fatalf("unexpected zone bounds: %+v", got.Structures.LiquidityZones[0])
	}
}

func TestPublicTradingChartNormalizesBrokerInstrument(t *testing.T) {
	for _, tc := range []struct {
		raw  string
		want string
	}{
		{raw: "XAUUSDm", want: "XAUUSD"},
		{raw: "XAUUSDc", want: "XAUUSD"},
		{raw: "XAUUSDz", want: "XAUUSD"},
		{raw: "XAUUSDr", want: "XAUUSD"},
		{raw: "XAUUSD.", want: "XAUUSD"},
		{raw: "XAUUSD-m", want: "XAUUSD"},
		{raw: "xauusdm", want: "XAUUSD"},
		{raw: "XAU/USD", want: "XAUUSD"},
		{raw: "", want: "XAUUSD"},
		{raw: "BTCUSDm", want: "BTCUSD"},
		{raw: "BTCUSDc", want: "BTCUSD"},
		{raw: "BTCUSDz", want: "BTCUSD"},
		{raw: "BTCUSDr", want: "BTCUSD"},
		{raw: "BTCUSD.", want: "BTCUSD"},
		{raw: "BTCUSD-m", want: "BTCUSD"},
		{raw: "btc/usd", want: "BTCUSD"},
		{raw: "ETHUSDm", want: "ETHUSD"},
		{raw: "ETHUSD-m", want: "ETHUSD"},
		{raw: "ETH/USD", want: "ETHUSD"},
		{raw: "EURUSD", want: "EURUSD"},
		{raw: "EURUSDm", want: "EURUSD"},
		{raw: "EURUSDc", want: "EURUSD"},
		{raw: "EURUSDr", want: "EURUSD"},
		{raw: "EURUSD.", want: "EURUSD"},
		{raw: "EUR/USD", want: "EURUSD"},
		{raw: "GBPUSDm", want: "GBPUSD"},
		{raw: "XAGUSDc", want: "XAGUSD"},
		{raw: "USD/JPY", want: "USDJPY"},
		{raw: "AUDUSDm", want: "AUDUSDm"},
	} {
		if got := normalizePublicInstrument(tc.raw); got != tc.want {
			t.Fatalf("normalizePublicInstrument(%q) = %q, want %q", tc.raw, got, tc.want)
		}
	}

	for _, sym := range []string{"XAUUSDm", "XAUUSDc", "XAUUSDz", "XAUUSD."} {
		resetPublicChartCache()
		engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			switch r.URL.Path {
			case "/v1/trading/autopilot/public-chart":
				_, _ = w.Write([]byte(`{"enabled":true}`))
			case "/v1/trading/candles":
				_ = json.NewEncoder(w).Encode(map[string]any{
					"instrument": sym,
					"items":      []any{},
				})
			case "/v1/trading/status":
				_ = json.NewEncoder(w).Encode(map[string]any{
					"instrument": sym,
					"quote": map[string]any{
						"instrument": sym,
						"bid":        "3650.10",
						"ask":        "3650.30",
						"spreadUsd":  "0.20", "spreadCostUsd": "0.0020", "spreadCostLot": "0.35",
					},
				})
			case "/v1/trading/public-chart/activity":
				_, _ = w.Write([]byte(`{"autopilotActive":false,"autopilotPhase":"off","positions":[],"markers":[],"decisions":[],"actions":[]}`))
			default:
				http.NotFound(w, r)
			}
		}))

		svc, err := tradingx.NewService(engine.URL, engine.Client())
		if err != nil {
			engine.Close()
			t.Fatal(err)
		}
		h := (&Features{Trading: svc}).PublicTradingChartHandler()
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, httptest.NewRequest(http.MethodGet, "/v1/public/trading/chart?timeframe=M15&count=100", nil))
		engine.Close()

		if rr.Code != http.StatusOK {
			t.Fatalf("%s status %d: %s", sym, rr.Code, rr.Body.String())
		}
		if strings.Contains(rr.Body.String(), sym) {
			t.Fatalf("leaked broker-suffixed symbol %q in public response: %s", sym, rr.Body.String())
		}
		var got publicChartResponse
		if err := json.Unmarshal(rr.Body.Bytes(), &got); err != nil {
			t.Fatal(err)
		}
		if got.Instrument != "XAUUSD" {
			t.Fatalf("expected Instrument=XAUUSD for %q, got %q", sym, got.Instrument)
		}
		if got.Quote == nil || got.Quote.Instrument != "XAUUSD" {
			t.Fatalf("expected Quote.Instrument=XAUUSD for %q, got %+v", sym, got.Quote)
		}
		if strings.Contains(rr.Body.String(), "spreadCost") {
			t.Fatalf("the spread cost tells the contract size and the lot limit: %s", rr.Body.String())
		}
	}
}

func TestPublicTradingChartCacheBucketing(t *testing.T) {
	for _, tc := range []struct {
		raw  string
		want int
	}{
		{raw: "", want: 300},
		{raw: "0", want: 300},
		{raw: "-10", want: 300},
		{raw: "invalid", want: 300},
		{raw: "1", want: 100},
		{raw: "17", want: 100},
		{raw: "100", want: 100},
		{raw: "101", want: 200},
		{raw: "250", want: 300},
		{raw: "450", want: 500},
		{raw: "500", want: 500},
		{raw: "9999", want: 500},
	} {
		if got := bucketPublicChartCount(tc.raw); got != tc.want {
			t.Fatalf("bucketPublicChartCount(%q) = %d, want %d", tc.raw, got, tc.want)
		}
	}

	resetPublicChartCache()
	var candleCalls atomic.Int32
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/v1/trading/autopilot/public-chart":
			_, _ = w.Write([]byte(`{"enabled":true}`))
		case "/v1/trading/candles":
			candleCalls.Add(1)
			if r.URL.Query().Get("count") != "100" {
				t.Errorf("expected bucketed count=100 upstream, got %q", r.URL.Query().Get("count"))
			}
			_, _ = w.Write([]byte(`{"instrument":"XAUUSD","items":[]}`))
		case "/v1/trading/status":
			_, _ = w.Write([]byte(`{}`))
		case "/v1/trading/public-chart/activity":
			_, _ = w.Write([]byte(`{"autopilotActive":false,"autopilotPhase":"off","positions":[],"markers":[],"decisions":[],"actions":[]}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer engine.Close()

	svc, err := tradingx.NewService(engine.URL, engine.Client())
	if err != nil {
		t.Fatal(err)
	}
	h := (&Features{Trading: svc}).PublicTradingChartHandler()

	// Arbitrary counts in [1..100] must snap to the same cache bucket (M15:100) and only hit upstream once
	for _, c := range []string{"1", "17", "42", "99", "100"} {
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, httptest.NewRequest(http.MethodGet, "/v1/public/trading/chart?timeframe=M15&count="+c, nil))
		if rr.Code != http.StatusOK {
			t.Fatalf("count=%s status=%d body=%s", c, rr.Code, rr.Body.String())
		}
	}
	if got := candleCalls.Load(); got != 1 {
		t.Fatalf("expected 1 upstream candles call for bucketed counts, got %d", got)
	}
	publicChartMu.Lock()
	cacheLen := len(publicChartCache)
	publicChartMu.Unlock()
	if cacheLen != 1 {
		t.Fatalf("expected 1 cache entry for bucketed counts, got %d", cacheLen)
	}
}

func TestPublicTradingChartVolumeProfile(t *testing.T) {
	resetPublicChartCache()

	var candlesPayload atomic.Value
	candlesPayload.Store(`{
		"instrument":"XAUUSD",
		"items":[],
		"structures":{
			"fvgs":[],
			"liquidityZones":[],
			"patternMarkers":[],
			"volumeProfile":{
				"poc":3645.5,
				"vah":3652.0,
				"val":3638.5,
				"prevDayPoc":3628.0,
				"prevDayVah":3635.0,
				"prevDayVal":3618.0,
				"prevDayPocNaked":true,
				"pricePosition":"inside_va",
				"distanceFromPocUsd":-1.25,
				"valueAreaWidthUsd":13.5,
				"pocVolumeSharePct":8.4,
				"sourceDay":"2026-12-02",
				"secret":"private-vp-field"
			}
		}
	}`)

	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/v1/trading/autopilot/public-chart":
			_, _ = w.Write([]byte(`{"enabled":true}`))
		case "/v1/trading/candles":
			_, _ = w.Write([]byte(candlesPayload.Load().(string)))
		case "/v1/trading/status":
			_, _ = w.Write([]byte(`{}`))
		case "/v1/trading/public-chart/activity":
			_, _ = w.Write([]byte(`{"autopilotActive":false,"autopilotPhase":"off","positions":[],"markers":[],"decisions":[],"actions":[]}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer engine.Close()

	svc, err := tradingx.NewService(engine.URL, engine.Client())
	if err != nil {
		t.Fatal(err)
	}
	h := (&Features{Trading: svc}).PublicTradingChartHandler()

	// 1. Valid full volumeProfile is forwarded and extra unknown fields are stripped.
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, httptest.NewRequest(http.MethodGet, PublicTradingChartPath+"?timeframe=M15&count=100", nil))
	if rr.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rr.Code, rr.Body.String())
	}
	if strings.Contains(rr.Body.String(), "private-") {
		t.Fatalf("leaked private field in response: %s", rr.Body.String())
	}
	var got1 publicChartResponse
	if err := json.Unmarshal(rr.Body.Bytes(), &got1); err != nil {
		t.Fatal(err)
	}
	if got1.Structures == nil || got1.Structures.VolumeProfile == nil {
		t.Fatalf("expected structures.volumeProfile, got: %s", rr.Body.String())
	}
	vp := got1.Structures.VolumeProfile
	if vp.Poc != 3645.5 || vp.Vah != 3652.0 || vp.Val != 3638.5 ||
		vp.PrevDayPoc == nil || *vp.PrevDayPoc != 3628.0 ||
		vp.PrevDayVah == nil || *vp.PrevDayVah != 3635.0 ||
		vp.PrevDayVal == nil || *vp.PrevDayVal != 3618.0 ||
		!vp.PrevDayPocNaked || vp.PricePosition != "inside_va" ||
		vp.DistanceFromPocUsd != -1.25 || vp.ValueAreaWidthUsd != 13.5 ||
		vp.PocVolumeSharePct != 8.4 || vp.SourceDay != "2026-12-02" {
		t.Fatalf("unexpected volumeProfile: %+v", vp)
	}

	// 2. Optional prevDay* omitted when null/absent, and sourceDay is trimmed & bounded.
	resetPublicChartCache()
	candlesPayload.Store(`{
		"instrument":"XAUUSD",
		"items":[],
		"structures":{
			"fvgs":[],
			"liquidityZones":[],
			"patternMarkers":[],
			"volumeProfile":{
				"poc":3645.5,
				"vah":3652.0,
				"val":3638.5,
				"prevDayPocNaked":false,
				"pricePosition":"at_poc",
				"distanceFromPocUsd":0,
				"valueAreaWidthUsd":13.5,
				"pocVolumeSharePct":8.4,
				"sourceDay":"  2026-12-02-extra-long-suffix  "
			}
		}
	}`)
	rr2 := httptest.NewRecorder()
	h.ServeHTTP(rr2, httptest.NewRequest(http.MethodGet, PublicTradingChartPath+"?timeframe=M15&count=200", nil))
	if rr2.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rr2.Code, rr2.Body.String())
	}
	body2 := rr2.Body.String()
	for _, omitted := range []string{"prevDayPoc\"", "prevDayVah\"", "prevDayVal\""} {
		if strings.Contains(body2, omitted) {
			t.Fatalf("expected %s to be omitted when nil: %s", omitted, body2)
		}
	}
	var got2 publicChartResponse
	if err := json.Unmarshal(rr2.Body.Bytes(), &got2); err != nil {
		t.Fatal(err)
	}
	if got2.Structures == nil || got2.Structures.VolumeProfile == nil {
		t.Fatalf("expected volumeProfile, got: %s", body2)
	}
	if got2.Structures.VolumeProfile.SourceDay != "2026-12-02-extra" {
		t.Fatalf("expected bounded sourceDay, got %q", got2.Structures.VolumeProfile.SourceDay)
	}

	// 3. Invalid pricePosition or bounds causes volumeProfile to be dropped cleanly.
	for i, badPayload := range []string{
		`{"instrument":"XAUUSD","items":[],"structures":{"fvgs":[],"liquidityZones":[],"patternMarkers":[],"volumeProfile":{"poc":3645.5,"vah":3652.0,"val":3638.5,"pricePosition":"private-position","sourceDay":"2026-12-02"}}}`,
		`{"instrument":"XAUUSD","items":[],"structures":{"fvgs":[],"liquidityZones":[],"patternMarkers":[],"volumeProfile":{"poc":0,"vah":3652.0,"val":3638.5,"pricePosition":"above_vah","sourceDay":"2026-12-02"}}}`,
		`{"instrument":"XAUUSD","items":[],"structures":{"fvgs":[],"liquidityZones":[],"patternMarkers":[],"volumeProfile":{"poc":3645.5,"vah":3630.0,"val":3638.5,"pricePosition":"below_val","sourceDay":"2026-12-02"}}}`,
		`{"instrument":"XAUUSD","items":[],"structures":{"fvgs":[],"liquidityZones":[],"patternMarkers":[],"volumeProfile":{"poc":3645.5,"vah":3652.0,"val":0,"pricePosition":"below_val","sourceDay":"2026-12-02"}}}`,
	} {
		resetPublicChartCache()
		candlesPayload.Store(badPayload)
		rrBad := httptest.NewRecorder()
		h.ServeHTTP(rrBad, httptest.NewRequest(http.MethodGet, PublicTradingChartPath+"?timeframe=M15&count=100", nil))
		if rrBad.Code != http.StatusOK {
			t.Fatalf("case %d status %d: %s", i, rrBad.Code, rrBad.Body.String())
		}
		if strings.Contains(rrBad.Body.String(), "private-") {
			t.Fatalf("case %d leaked private data: %s", i, rrBad.Body.String())
		}
		var gotBad publicChartResponse
		if err := json.Unmarshal(rrBad.Body.Bytes(), &gotBad); err != nil {
			t.Fatal(err)
		}
		if gotBad.Structures == nil || gotBad.Structures.VolumeProfile != nil {
			t.Fatalf("case %d expected nil volumeProfile, got: %s", i, rrBad.Body.String())
		}
	}

	// 4. Direct sanitization handles non-finite floats and optional prevDay* bounds.
	nan := math.NaN()
	inf := math.Inf(1)
	neg := -10.0
	validPrev := 3628.0
	sanitized := sanitizePublicChartStructures(&publicChartStructures{
		VolumeProfile: &publicChartVolumeProfile{
			Poc:                3645.5,
			Vah:                3652.0,
			Val:                3638.5,
			PrevDayPoc:         &nan,
			PrevDayVah:         &inf,
			PrevDayVal:         &neg,
			PricePosition:      "above_vah",
			DistanceFromPocUsd: -1.25,
			ValueAreaWidthUsd:  13.5,
			PocVolumeSharePct:  8.4,
			SourceDay:          "2026-12-02",
		},
	})
	if sanitized == nil || sanitized.VolumeProfile == nil {
		t.Fatal("expected sanitized volumeProfile")
	}
	if sanitized.VolumeProfile.PrevDayPoc != nil || sanitized.VolumeProfile.PrevDayVah != nil || sanitized.VolumeProfile.PrevDayVal != nil {
		t.Fatalf("expected invalid prevDay* fields to be stripped, got: %+v", sanitized.VolumeProfile)
	}
	if got := sanitizePublicChartStructures(&publicChartStructures{
		VolumeProfile: &publicChartVolumeProfile{
			Poc:                nan,
			Vah:                3652.0,
			Val:                3638.5,
			PrevDayPoc:         &validPrev,
			PricePosition:      "inside_va",
			DistanceFromPocUsd: 0,
			ValueAreaWidthUsd:  13.5,
			PocVolumeSharePct:  8.4,
			SourceDay:          "2026-12-02",
		},
	}); got == nil || got.VolumeProfile != nil {
		t.Fatalf("expected non-finite poc to drop volumeProfile, got: %+v", got)
	}
}

func TestValidInstrumentPriceBounds(t *testing.T) {
	cases := []struct {
		inst  string
		price float64
		want  bool
	}{
		{"XAUUSD", 500, true},
		{"XAUUSD", 3650.5, true},
		{"XAUUSD", 20000, true},
		{"XAUUSD", 499.9, false},
		{"XAUUSD", 20001, false},
		{"BTCUSDm", 10000, true},
		{"BTCUSD", 95000, true},
		{"BTCUSD", 500000, true},
		{"BTCUSD", 9999, false},
		{"BTCUSD", 500001, false},
		{"ETHUSDc", 200, true},
		{"ETHUSD", 3400, true},
		{"ETHUSD", 50000, true},
		{"ETHUSD", 199, false},
		{"ETHUSD", 50001, false},
		{"EURUSDr", 0.5, true},
		{"EURUSD", 1.085, true},
		{"EURUSD", 2.5, true},
		{"EURUSD", 0.49, false},
		{"EURUSD", 2.51, false},
		{"GBPUSDm", 1.27, true},
		{"GBPUSD", 2.51, false},
		{"XAGUSD", 42.6, true},
		{"XAGUSD", 4.9, false},
		{"XAGUSD", 1001, false},
		{"USDJPYc", 157.03, true},
		{"USDJPY", 49.9, false},
		{"USDJPY", 401, false},
		{"XAUUSD", math.NaN(), false},
		{"BTCUSD", math.Inf(1), false},
	}
	for _, tc := range cases {
		if got := validInstrumentPrice(tc.inst, tc.price); got != tc.want {
			t.Fatalf("validInstrumentPrice(%q, %v) = %v, want %v", tc.inst, tc.price, got, tc.want)
		}
	}

	btcTrigger := 95000.0
	btcValidInv := 92500.0
	btcBadInv := 1500.0
	actBTC := publicChartActivity{
		PlanVisuals: []publicChartPlanVisual{
			{Side: "buy", Trigger: &btcTrigger, Invalidation: &btcValidInv},
			{Side: "sell", Trigger: &btcTrigger, Invalidation: &btcBadInv},
		},
	}
	actBTC.omitUnknownEntries("BTCUSD")
	if actBTC.PlanVisuals[0].Invalidation == nil || *actBTC.PlanVisuals[0].Invalidation != 92500.0 {
		t.Fatalf("expected valid BTCUSD invalidation preserved, got %+v", actBTC.PlanVisuals[0])
	}
	if actBTC.PlanVisuals[1].Invalidation != nil {
		t.Fatalf("expected out-of-bounds BTCUSD invalidation cleared, got %+v", actBTC.PlanVisuals[1])
	}

	eurTrigger := 1.0850
	eurValidInv := 1.0810
	eurBadInv := 100.0
	actEUR := publicChartActivity{
		PlanVisuals: []publicChartPlanVisual{
			{Side: "buy", Trigger: &eurTrigger, Invalidation: &eurValidInv},
			{Side: "sell", Trigger: &eurTrigger, Invalidation: &eurBadInv},
		},
	}
	actEUR.omitUnknownEntries("EURUSD")
	if actEUR.PlanVisuals[0].Invalidation == nil || *actEUR.PlanVisuals[0].Invalidation != 1.0810 {
		t.Fatalf("expected valid EURUSD invalidation preserved, got %+v", actEUR.PlanVisuals[0])
	}
	if actEUR.PlanVisuals[1].Invalidation != nil {
		t.Fatalf("expected out-of-bounds EURUSD invalidation cleared, got %+v", actEUR.PlanVisuals[1])
	}
}

func TestPublicTradingChartCacheSeparatesInstruments(t *testing.T) {
	resetPublicChartCache()
	var activeInst atomic.Value
	activeInst.Store("XAUUSD")
	var candleCalls atomic.Int32

	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		inst := activeInst.Load().(string)
		switch r.URL.Path {
		case "/v1/trading/autopilot/public-chart":
			_, _ = w.Write([]byte(`{"enabled":true}`))
		case "/v1/trading/status":
			_ = json.NewEncoder(w).Encode(map[string]any{"instrument": inst})
		case "/v1/trading/candles":
			candleCalls.Add(1)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"instrument": inst,
				"items":      []any{},
			})
		case "/v1/trading/public-chart/activity":
			_, _ = w.Write([]byte(`{"autopilotActive":false,"autopilotPhase":"off","positions":[],"markers":[],"decisions":[],"actions":[]}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer engine.Close()

	svc, err := tradingx.NewService(engine.URL, engine.Client())
	if err != nil {
		t.Fatal(err)
	}
	h := (&Features{Trading: svc}).PublicTradingChartHandler()

	// 1. Fetch XAUUSD -> cached under XAUUSD:M15:100
	rr1 := httptest.NewRecorder()
	h.ServeHTTP(rr1, httptest.NewRequest(http.MethodGet, "/v1/public/trading/chart?timeframe=M15&count=100", nil))
	if rr1.Code != http.StatusOK {
		t.Fatalf("xau status %d: %s", rr1.Code, rr1.Body.String())
	}
	var got1 publicChartResponse
	if err := json.Unmarshal(rr1.Body.Bytes(), &got1); err != nil {
		t.Fatal(err)
	}
	if got1.Instrument != "XAUUSD" {
		t.Fatalf("expected XAUUSD, got %q", got1.Instrument)
	}

	// 2. Switch active instrument to BTCUSDm -> must NOT serve stale XAUUSD cache
	activeInst.Store("BTCUSDm")
	rr2 := httptest.NewRecorder()
	h.ServeHTTP(rr2, httptest.NewRequest(http.MethodGet, "/v1/public/trading/chart?timeframe=M15&count=100", nil))
	if rr2.Code != http.StatusOK {
		t.Fatalf("btc status %d: %s", rr2.Code, rr2.Body.String())
	}
	var got2 publicChartResponse
	if err := json.Unmarshal(rr2.Body.Bytes(), &got2); err != nil {
		t.Fatal(err)
	}
	if got2.Instrument != "BTCUSD" {
		t.Fatalf("expected BTCUSD after instrument switch, got %q", got2.Instrument)
	}
	if got := candleCalls.Load(); got != 2 {
		t.Fatalf("expected 2 upstream candle fetches (one per instrument), got %d", got)
	}
}

func TestPublicTradingChartRateLimitsWithoutInstrument(t *testing.T) {
	resetPublicChartCache()
	var upstreamCalls atomic.Int32
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		upstreamCalls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/v1/trading/autopilot/public-chart":
			_, _ = w.Write([]byte(`{"enabled":true}`))
		case "/v1/trading/status":
			_, _ = w.Write([]byte(`{"instrument":"XAUUSD"}`))
		case "/v1/trading/candles":
			_, _ = w.Write([]byte(`{"instrument":"XAUUSD","items":[]}`))
		case "/v1/trading/public-chart/activity":
			_, _ = w.Write([]byte(`{"autopilotActive":false,"autopilotPhase":"off","positions":[],"markers":[],"decisions":[],"actions":[]}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer engine.Close()

	svc, err := tradingx.NewService(engine.URL, engine.Client())
	if err != nil {
		t.Fatal(err)
	}
	h := (&Features{Trading: svc}).PublicTradingChartHandler()
	got429 := false
	for range publicGuestBurst + 5 {
		req := httptest.NewRequest(http.MethodGet, "/v1/public/trading/chart", nil)
		req.Header.Set("CF-Connecting-IP", "203.0.113.77")
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, req)
		if rr.Code == http.StatusTooManyRequests {
			got429 = true
			break
		}
	}
	if !got429 {
		t.Fatal("expected 429 Too Many Requests when flooding /v1/public/trading/chart without ?instrument=")
	}
}

func TestSanitizePublicChartMarketContextAndTrendContext(t *testing.T) {
	adxValid := 27.5
	rvolValid := 1.4
	out := sanitizePublicChartStructures(&publicChartStructures{
		PatternMarkers: []publicChartPatternMarker{
			{Time: 1000, Price: 3640, Kind: "bullish_sweep", Side: "buy", Label: "Bull Sweep", TrendContext: "trend_aligned", Muted: false},
			{Time: 1300, Price: 3650, Kind: "bearish_sweep", Side: "sell", Label: "Bear Sweep", TrendContext: "bogus_context", Muted: true},
		},
		MarketContext: &publicChartMarketContext{
			H1Trend:     "bullish",
			M15Trend:    "ranging",
			OwnTrend:    "bullish",
			Adx:         &adxValid,
			Rvol:        &rvolValid,
			VolumeState: "high",
			Session:     "LONDON_NY_OVERLAP",
			Regime:      "trending_bull",
		},
	})
	if out == nil || out.MarketContext == nil {
		t.Fatal("expected sanitized marketContext to be preserved")
	}
	if out.MarketContext.H1Trend != "bullish" || out.MarketContext.M15Trend != "ranging" || out.MarketContext.OwnTrend != "bullish" {
		t.Fatalf("unexpected trends: %+v", out.MarketContext)
	}
	if out.MarketContext.Adx == nil || *out.MarketContext.Adx != 27.5 || out.MarketContext.Rvol == nil || *out.MarketContext.Rvol != 1.4 {
		t.Fatalf("unexpected adx/rvol: %+v", out.MarketContext)
	}
	if out.PatternMarkers[0].TrendContext != "trend_aligned" || out.PatternMarkers[0].Muted {
		t.Fatalf("unexpected first marker: %+v", out.PatternMarkers[0])
	}
	if out.PatternMarkers[1].TrendContext != "" || !out.PatternMarkers[1].Muted {
		t.Fatalf("expected invalid trendContext cleared while muted preserved: %+v", out.PatternMarkers[1])
	}

	adxBad := 150.0
	rvolBad := -0.5
	nan := math.NaN()
	if sanitizePublicChartMarketContext(&publicChartMarketContext{OwnTrend: "bad", Session: "LONDON", Regime: "ranging"}) != nil {
		t.Fatal("expected invalid ownTrend to drop marketContext")
	}
	if sanitizePublicChartMarketContext(&publicChartMarketContext{OwnTrend: "bullish", Session: "INVALID", Regime: "ranging"}) != nil {
		t.Fatal("expected invalid session to drop marketContext")
	}
	if sanitizePublicChartMarketContext(&publicChartMarketContext{OwnTrend: "bullish", Session: "ASIA", Regime: "invalid"}) != nil {
		t.Fatal("expected invalid regime to drop marketContext")
	}
	bounded := sanitizePublicChartMarketContext(&publicChartMarketContext{
		H1Trend:     "invalid",
		OwnTrend:    "ranging",
		Adx:         &adxBad,
		Rvol:        &rvolBad,
		VolumeState: "secret",
		Session:     "OFF_HOURS",
		Regime:      "ranging",
	})
	if bounded == nil || bounded.H1Trend != "" || bounded.VolumeState != "" || bounded.Adx != nil || bounded.Rvol != nil {
		t.Fatalf("expected out-of-range adx/rvol and invalid optional enums cleared: %+v", bounded)
	}
	nanCtx := sanitizePublicChartMarketContext(&publicChartMarketContext{
		OwnTrend: "ranging",
		Adx:      &nan,
		Rvol:     &nan,
		Session:  "ASIA",
		Regime:   "ranging",
	})
	if nanCtx == nil || nanCtx.Adx != nil || nanCtx.Rvol != nil {
		t.Fatalf("expected NaN adx/rvol cleared: %+v", nanCtx)
	}
}
