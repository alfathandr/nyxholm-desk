package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestTradingOrderBookHandler(t *testing.T) {
	var seenMethod, seenPath, seenQuery string
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/trading/orderbook" {
			seenMethod = r.Method
			seenPath = r.URL.Path
			seenQuery = r.URL.RawQuery
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"instrument": "BTCUSD",
				"source":     "binance_fapi",
				"depth":      20,
				"bids":       [][]string{{"95000.50", "1.25"}},
				"asks":       [][]string{{"95001.00", "0.80"}},
			})
			return
		}
		http.NotFound(w, r)
	}))
	defer engine.Close()

	h := newTradingHarness(t, engine.URL)

	// Unauthenticated request must be rejected.
	if r := h.do("GET", "/v1/trading/orderbook?depth=20", nil, nil); r.status != http.StatusUnauthorized {
		t.Fatalf("unauthenticated GET /v1/trading/orderbook: got %d, want 401 (%s)", r.status, r.body)
	}

	_, access := h.onboard()

	// Authenticated GET with ?depth=20 proxies cleanly to trading-engine.
	res := h.do("GET", "/v1/trading/orderbook?depth=20", nil, bearer(access))
	if res.status != http.StatusOK {
		t.Fatalf("GET /v1/trading/orderbook?depth=20: got %d %s, want 200", res.status, res.body)
	}
	if seenMethod != http.MethodGet || seenPath != "/v1/trading/orderbook" || seenQuery != "depth=20" {
		t.Fatalf("unexpected upstream request: method=%q path=%q query=%q", seenMethod, seenPath, seenQuery)
	}
	body := res.json(t)
	if body["instrument"] != "BTCUSD" || body["source"] != "binance_fapi" {
		t.Fatalf("unexpected orderbook response: %v", body)
	}
	if got := res.header.Get("Cache-Control"); got != "no-store" {
		t.Fatalf("Cache-Control: got %q, want no-store", got)
	}

	// HEAD request succeeds with empty body.
	headRes := h.do("HEAD", "/v1/trading/orderbook?depth=10", nil, bearer(access))
	if headRes.status != http.StatusOK {
		t.Fatalf("HEAD /v1/trading/orderbook: got %d, want 200", headRes.status)
	}
	if len(headRes.body) != 0 {
		t.Fatalf("HEAD /v1/trading/orderbook body: got %q, want empty", headRes.body)
	}
	if seenQuery != "depth=10" {
		t.Fatalf("HEAD upstream query: got %q, want depth=10", seenQuery)
	}

	// Unsupported method returns 405 with Allow header.
	postRes := h.do("POST", "/v1/trading/orderbook", map[string]any{}, bearer(access))
	if postRes.status != http.StatusMethodNotAllowed {
		t.Fatalf("POST /v1/trading/orderbook: got %d, want 405", postRes.status)
	}
	if allow := postRes.header.Get("Allow"); allow != "GET, HEAD" {
		t.Fatalf("Allow header: got %q, want %q", allow, "GET, HEAD")
	}

	// Unconfigured trading engine returns 503 trading_not_configured.
	hNoTrading := newHarness(t, true)
	_, accessNoTrading := hNoTrading.onboard()
	unconf := hNoTrading.do("GET", "/v1/trading/orderbook?depth=20", nil, bearer(accessNoTrading))
	if unconf.status != http.StatusServiceUnavailable || unconf.json(t)["code"] != "trading_not_configured" {
		t.Fatalf("unconfigured GET /v1/trading/orderbook: got %d %s, want 503 trading_not_configured", unconf.status, unconf.body)
	}
}
