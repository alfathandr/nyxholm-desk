package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestTradingBacktestHandlerPassthrough(t *testing.T) {
	var seenMethod, seenPath, seenQuery, seenBody string
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.URL.Path, "/v1/trading/backtest/") {
			http.NotFound(w, r)
			return
		}
		seenMethod, seenPath, seenQuery = r.Method, r.URL.Path, r.URL.RawQuery
		if b, err := io.ReadAll(r.Body); err == nil {
			seenBody = string(b)
		}
		w.Header().Set("Content-Type", "application/json")
		if r.Method == http.MethodPost {
			w.WriteHeader(http.StatusAccepted)
		}
		_, _ = w.Write([]byte(`{"items":[{"time":1,"open":1,"high":1,"low":1,"close":1,"volume":1}]}`))
	}))
	defer engine.Close()

	h := newTradingHarness(t, engine.URL)

	if r := h.do("GET", "/v1/trading/backtest/candles?symbol=XAUUSD", nil, nil); r.status != http.StatusUnauthorized {
		t.Fatalf("unauthenticated GET: got %d, want 401", r.status)
	}

	_, access := h.onboard()

	res := h.do("GET", "/v1/trading/backtest/candles?symbol=XAUUSD&timeframe=M5&from=1&to=2", nil, bearer(access))
	if res.status != http.StatusOK {
		t.Fatalf("GET candles: got %d %s, want 200", res.status, res.body)
	}
	if seenMethod != http.MethodGet || seenPath != "/v1/trading/backtest/candles" ||
		seenQuery != "symbol=XAUUSD&timeframe=M5&from=1&to=2" {
		t.Fatalf("unexpected upstream GET: method=%q path=%q query=%q", seenMethod, seenPath, seenQuery)
	}
	if got := res.header.Get("Cache-Control"); got != "no-store" {
		t.Fatalf("Cache-Control: got %q, want no-store", got)
	}
	if items, ok := res.json(t)["items"].([]any); !ok || len(items) != 1 {
		t.Fatalf("unexpected candles body: %s", res.body)
	}

	post := h.do("POST", "/v1/trading/backtest/runs", map[string]any{"symbol": "XAUUSD"}, bearer(access))
	if post.status != http.StatusAccepted {
		t.Fatalf("POST runs: got %d %s, want 202", post.status, post.body)
	}
	if seenMethod != http.MethodPost || !strings.Contains(seenBody, `"symbol":"XAUUSD"`) {
		t.Fatalf("unexpected upstream POST: method=%q body=%q", seenMethod, seenBody)
	}

	head := h.do("HEAD", "/v1/trading/backtest/reports", nil, bearer(access))
	if head.status != http.StatusOK || len(head.body) != 0 {
		t.Fatalf("HEAD reports: got %d body %q", head.status, head.body)
	}

	if put := h.do("PUT", "/v1/trading/backtest/runs", map[string]any{}, bearer(access)); put.status != http.StatusMethodNotAllowed {
		t.Fatalf("PUT: got %d, want 405", put.status)
	} else if allow := put.header.Get("Allow"); allow != "GET, HEAD, POST" {
		t.Fatalf("Allow header: got %q", allow)
	}

	big := strings.Repeat("a", (256<<10)+1)
	tooBig := h.do("POST", "/v1/trading/backtest/runs", map[string]any{"pad": big}, bearer(access))
	if tooBig.status != http.StatusRequestEntityTooLarge {
		t.Fatalf("oversized POST: got %d, want 413", tooBig.status)
	}
}
