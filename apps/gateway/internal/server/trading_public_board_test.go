package server

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

// Every object also carries fields a guest must never see.
const leak = `"mode":"private-mode","balance":"private-1","accountId":"private-2","comment":"private-3"`

const boardBody = `{` + leak + `,
	"updatedAt":"2026-12-25T10:00:00Z","activeInstrument":"XAUUSD","chat":false,
	"autopilot":{` + leak + `,"phase":"active","running":false,"guarding":false,
		"lastCycleAt":"2026-12-25T09:59:30Z","nextCycleAt":null},
	"instruments":[{` + leak + `,"symbol":"XAUUSD","digits":2,"price":"4482.15","changePct":0.84,
		"spark":[4461.2,4463.9],"watched":true,"marketOpen":null,"isStale":false},
		{"symbol":"XAUUSDc","digits":2,"price":"1"}],
	"positions":[{` + leak + `,"id":"p_3f9c1a7be2d04c11","symbol":"XAUUSD","botId":"private-bot","side":"buy",
		"volume":"0.02","entryPrice":"4478.95","currentPrice":null,"stopLoss":"4471.20","takeProfit":"4498.00",
		"stopKind":"sl","pnlUsd":"-6.40","rMultiple":0.41,"openedAt":"2026-12-25T09:48:00Z"}],
	"trades":[{` + leak + `,"id":"t_91b0c4d2e7f54a08","symbol":"XAUUSD","botId":"ai_autopilot","side":"buy",
		"volume":"0.02","entryPrice":"4461.30","exitPrice":"4474.80","exitReason":"private-reason",
		"pnlUsd":"27.00","closedAt":"2026-12-25T08:47:00Z"},
		{"id":"123456789","symbol":"XAUUSD","side":"buy","closedAt":"2026-12-25T08:47:00Z"}],
	"decisions":[{` + leak + `,"id":"d_5a7e20c1f3b94d66","symbol":"XAUUSD","botId":"ai_autopilot","cycle":248,
		"at":"2026-12-25T09:59:30Z","price":"4482.06","outcome":"hold","market":"M5 bullish.",
		"positions":null,"decision":"Tunggu.","actions":["SL ke titik impas"]}]}`

const boardWant = `{
	"updatedAt":"2026-12-25T10:00:00Z","activeInstrument":"XAUUSD","chat":false,
	"autopilot":{"phase":"active","running":false,"guarding":false,"lastCycleAt":"2026-12-25T09:59:30Z","nextCycleAt":null},
	"instruments":[{"symbol":"XAUUSD","digits":2,"price":"4482.15","changePct":0.84,"spark":[4461.2,4463.9],
		"watched":true,"marketOpen":null,"isStale":false}],
	"positions":[{"id":"p_3f9c1a7be2d04c11","symbol":"XAUUSD","botId":null,"side":"buy","volume":"0.02",
		"entryPrice":"4478.95","currentPrice":null,"stopLoss":"4471.20","takeProfit":"4498.00","stopKind":"sl",
		"pnlUsd":"-6.40","rMultiple":0.41,"openedAt":"2026-12-25T09:48:00Z"}],
	"trades":[{"id":"t_91b0c4d2e7f54a08","symbol":"XAUUSD","botId":"ai_autopilot","side":"buy","volume":"0.02",
		"entryPrice":"4461.30","exitPrice":"4474.80","exitReason":null,"pnlUsd":"27.00","closedAt":"2026-12-25T08:47:00Z"}],
	"decisions":[{"id":"d_5a7e20c1f3b94d66","symbol":"XAUUSD","botId":"ai_autopilot","cycle":248,
		"at":"2026-12-25T09:59:30Z","price":"4482.06","outcome":"hold","market":"M5 bullish.","positions":null,
		"decision":"Tunggu.","actions":["SL ke titik impas"]}]}`

// guestEngine is a fake trading-engine that records every call it gets.
type guestEngine struct {
	*httptest.Server
	mu       sync.Mutex
	calls    []string
	disabled atomic.Bool
	board    atomic.Value // string; "" = 503
	delay    time.Duration
}

func newGuestEngine(t *testing.T) *guestEngine {
	t.Helper()
	e := &guestEngine{}
	e.board.Store(boardBody)
	e.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		e.mu.Lock()
		e.calls = append(e.calls, r.Method+" "+r.URL.RequestURI())
		e.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		inst := r.URL.Query().Get("instrument")
		switch r.URL.Path {
		case "/v1/trading/autopilot/public-chart":
			_, _ = fmt.Fprintf(w, `{"enabled":%t}`, !e.disabled.Load())
		case "/v1/trading/public-chart/board":
			time.Sleep(e.delay)
			body := e.board.Load().(string)
			if body == "" {
				w.WriteHeader(http.StatusServiceUnavailable)
				return
			}
			_, _ = io.WriteString(w, body)
		case "/v1/trading/status":
			_, _ = io.WriteString(w, `{"instrument":"XAUUSDm","mode":"real","quote":{"instrument":"XAUUSDm","bid":"4482.15","ask":"4482.35"}}`)
		case "/v1/trading/candles":
			_, _ = io.WriteString(w, `{"instrument":"XAUUSDm","timeframe":"M15","source":"x","items":[{"time":1,"open":"1","high":"1","low":"1","close":"1"}]}`)
		case "/v1/trading/public-chart/market":
			_, _ = fmt.Fprintf(w, `{"instrument":%q,"timeframe":"M15",%s,"items":[{"time":2,"open":"2","high":"2","low":"2","close":"2","volume":"7"}],
				"quote":{"instrument":%q,"bid":"90120.10","ask":"90130.10","account":"private-4"}}`, inst, leak, inst)
		case "/v1/trading/public-chart/activity":
			plans := `"planVisuals":[{"side":"buy","trigger":4482}],"latestPlanCycle":7,`
			if inst != "" && inst != "XAUUSD" {
				plans = ""
			}
			_, _ = io.WriteString(w, `{`+plans+`"autopilotPhase":"active","positions":[],"markers":[],"decisions":[],"actions":[]}`)
		case "/v1/trading/quote": // the exchange-rate refresh of the gateway itself, not a guest
			w.WriteHeader(http.StatusNotFound)
		default:
			t.Errorf("unexpected upstream call: %s %s", r.Method, r.URL)
		}
	}))
	t.Cleanup(e.Close)
	return e
}

func (e *guestEngine) count(prefix string) (n int) {
	e.mu.Lock()
	defer e.mu.Unlock()
	for _, c := range e.calls {
		if strings.HasPrefix(c, prefix) {
			n++
		}
	}
	return n
}

func (e *guestEngine) features(t *testing.T) *Features {
	t.Helper()
	svc, err := tradingx.NewService(e.URL, e.Client())
	if err != nil {
		t.Fatal(err)
	}
	return &Features{Trading: svc}
}

func guestGet(h http.Handler, method, target string) *httptest.ResponseRecorder {
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, httptest.NewRequest(method, target, nil))
	return rr
}

const boardPath = "/v1/public/trading/board"

func TestPublicBoardIsExactlyTheContract(t *testing.T) {
	rr := guestGet(newGuestEngine(t).features(t).PublicTradingBoardHandler(), "GET", boardPath)
	if rr.Code != 200 || rr.Header().Get("Cache-Control") != "no-store" || rr.Header().Get("Access-Control-Allow-Origin") != "" {
		t.Fatalf("%d %v", rr.Code, rr.Header())
	}
	var got, want any
	if err := json.Unmarshal(rr.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal([]byte(boardWant), &want); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got  %s\nwant %s", rr.Body, boardWant)
	}
}

func TestPublicBoardRefusesPartialAnswers(t *testing.T) {
	for name, body := range map[string]string{
		"down":             "",
		"empty object":     "{}",
		"no positions":     strings.Replace(boardBody, `"positions":[{`, `"other":[{`, 1),
		"raw position id":  strings.Replace(boardBody, "p_3f9c1a7be2d04c11", "987654321", 1),
		"not a JSON board": "[]",
	} {
		e := newGuestEngine(t)
		e.board.Store(body)
		rr := guestGet(e.features(t).PublicTradingBoardHandler(), "GET", boardPath)
		if rr.Code != 503 || strings.TrimSpace(rr.Body.String()) != `{"error":"unavailable"}` {
			t.Errorf("%s: %d %s", name, rr.Code, rr.Body)
		}
	}
}

func TestPublicBoardHonoursTheOwnerSwitch(t *testing.T) {
	e := newGuestEngine(t)
	e.disabled.Store(true)
	rr := guestGet(e.features(t).PublicTradingBoardHandler(), "GET", boardPath)
	if rr.Code != 404 || strings.TrimSpace(rr.Body.String()) != `{"error":"public_chart_disabled"}` {
		t.Fatalf("%d %s", rr.Code, rr.Body)
	}
	if e.count("GET /v1/trading/public-chart/board") != 0 {
		t.Fatal("the board was read although the owner switched it off")
	}
}

func TestPublicBoardSharesOneEngineRead(t *testing.T) {
	e := newGuestEngine(t)
	e.delay = 50 * time.Millisecond
	h := e.features(t).PublicTradingBoardHandler()
	var wg sync.WaitGroup
	for range 30 {
		wg.Go(func() {
			if rr := guestGet(h, "GET", boardPath); rr.Code != 200 {
				t.Errorf("status %d", rr.Code)
			}
		})
	}
	wg.Wait()
	if n := e.count(""); n != 2 { // the switch and the board
		t.Fatalf("%d engine calls for 30 guests", n)
	}
}

func TestPublicBoardLimitsEachAddress(t *testing.T) {
	h := newGuestEngine(t).features(t).PublicTradingBoardHandler()
	ask := func(ip string) *httptest.ResponseRecorder {
		req := httptest.NewRequest("GET", boardPath, nil)
		req.Header.Set("CF-Connecting-IP", ip)
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, req)
		return rr
	}
	var limited *httptest.ResponseRecorder
	for range publicGuestBurst + 10 {
		if rr := ask("203.0.113.7"); rr.Code == 429 {
			limited = rr
		}
	}
	if limited == nil || limited.Header().Get("Retry-After") == "" {
		t.Fatal("one address was never limited")
	}
	if rr := ask("203.0.113.8"); rr.Code != 200 {
		t.Fatalf("another address got %d", rr.Code)
	}
}

// Through the full router: outside the login gates, read-only, and blind to cookies and tokens.
func TestPublicBoardNeedsNoLogin(t *testing.T) {
	e := newGuestEngine(t)
	h := newTradingHarness(t, e.URL)
	if r := h.do("GET", boardPath, nil, nil); r.status != 200 {
		t.Fatalf("guest: %d %s", r.status, r.body)
	}
	if r := h.do("GET", boardPath, nil, bearer("not-a-token")); r.status != 200 {
		t.Fatalf("stray token: %d", r.status)
	}
	for _, m := range []string{"POST", "PUT", "DELETE"} {
		if r := h.do(m, boardPath, map[string]string{}, nil); r.status != 405 {
			t.Errorf("%s: %d, want 405", m, r.status)
		}
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	if slices.ContainsFunc(e.calls, func(c string) bool { return !strings.HasPrefix(c, "GET ") }) {
		t.Fatalf("a guest caused a write: %v", e.calls)
	}
}

func TestPublicChartOfAnotherInstrument(t *testing.T) {
	resetPublicChartCache()
	e := newGuestEngine(t)
	h := e.features(t).PublicTradingChartHandler()
	const path = "/v1/public/trading/chart"

	plain := guestGet(h, "GET", path).Body.String()
	named := guestGet(h, "GET", path+"?instrument=XAUUSD").Body.String()
	if plain != named || !strings.Contains(plain, `"latestPlanCycle":7`) {
		t.Fatalf("active instrument by name differs:\n%s\n%s", plain, named)
	}

	btc := guestGet(h, "GET", path+"?instrument=BTCUSD")
	body := btc.Body.String()
	if btc.Code != 200 || !strings.Contains(body, `"instrument":"BTCUSD"`) || !strings.Contains(body, `"90120.10"`) ||
		!strings.Contains(body, `"volume":"7"`) {
		t.Fatalf("%d %s", btc.Code, body)
	}
	for _, s := range []string{"private-", "planVisuals", "latestPlanCycle", "4482"} {
		if strings.Contains(body, s) {
			t.Errorf("BTCUSD answer contains %q: %s", s, body)
		}
	}
	// Cached per instrument, and the page without a parameter still gets the active one.
	if again := guestGet(h, "GET", path).Body.String(); again != plain {
		t.Fatalf("page without a parameter changed: %s", again)
	}
	for _, bad := range []string{"DOGEUSD", "XAUUSDm", ""} {
		if rr := guestGet(h, "GET", path+"?instrument="+bad); rr.Code != 400 {
			t.Errorf("instrument %q: %d, want 400", bad, rr.Code)
		}
	}
	if e.count("GET ") != e.count("") {
		t.Fatalf("a guest caused a write: %v", e.calls)
	}
}

func TestPublicChartCacheHoldsEveryCombination(t *testing.T) {
	resetPublicChartCache()
	e := newGuestEngine(t)
	f := e.features(t)
	for range 2 {
		h := f.PublicTradingChartHandler() // a new guest limit, the same cache
		for _, inst := range publicInstruments {
			for _, tf := range []string{"M1", "M5", "M15", "H1", "H4"} {
				if rr := guestGet(h, "GET", "/v1/public/trading/chart?instrument="+inst+"&timeframe="+tf); rr.Code != 200 {
					t.Fatalf("%s %s: %d", inst, tf, rr.Code)
				}
			}
		}
	}
	// Every instrument but the active one, in five timeframes.
	want := (len(publicInstruments) - 1) * 5
	if n := e.count("GET /v1/trading/public-chart/market"); n != want {
		t.Fatalf("%d market reads for %d combinations", n, want)
	}
}
