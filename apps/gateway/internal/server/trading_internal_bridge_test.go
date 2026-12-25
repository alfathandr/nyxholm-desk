package server

import (
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/fxrate"
)

// rewriteTransport sends every request to the test server, keeping the path, so fxrate can be exercised offline.
type rewriteTransport struct{ target *url.URL }

func (rt rewriteTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	req = req.Clone(req.Context())
	req.URL.Scheme = rt.target.Scheme
	req.URL.Host = rt.target.Host
	return http.DefaultTransport.RoundTrip(req)
}

func internalBridgeCall(t *testing.T, h *harness, method, path, token string, hdr map[string]string, body string) *httptest.ResponseRecorder {
	t.Helper()
	px := h.wired.TradingEgressProxy
	px.SetProxyToken("tok-123")
	req := httptest.NewRequest(method, path, strings.NewReader(body))
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	for k, v := range hdr {
		req.Header.Set(k, v)
	}
	rr := httptest.NewRecorder()
	px.ServeHTTP(rr, req)
	return rr
}

func TestInternalAIRouterConfigRequiresTokenAndShape(t *testing.T) {
	h := newHarness(t, true)
	const path = "/internal/trading/ai-router/config"

	if rr := internalBridgeCall(t, h, http.MethodGet, path, "", nil, ""); rr.Code != http.StatusUnauthorized {
		t.Fatalf("no token GET: %d", rr.Code)
	}
	if rr := internalBridgeCall(t, h, http.MethodGet, path, "wrong", nil, ""); rr.Code != http.StatusUnauthorized {
		t.Fatalf("wrong token GET: %d", rr.Code)
	}
	if rr := internalBridgeCall(t, h, http.MethodPut, path, "", nil, `{"preset":"optimal_antigravity"}`); rr.Code != http.StatusUnauthorized {
		t.Fatalf("no token PUT: %d", rr.Code)
	}

	rr := internalBridgeCall(t, h, http.MethodGet, path, "tok-123", nil, "")
	var cfg tradingAIRouterConfigResponse
	if rr.Code != http.StatusOK || json.Unmarshal(rr.Body.Bytes(), &cfg) != nil {
		t.Fatalf("GET config %d %s", rr.Code, rr.Body.String())
	}
	if len(cfg.Catalog) != 6 || len(cfg.Presets) != 4 || len(cfg.Roles) != 6 {
		t.Fatalf("GET config shape: catalog=%d presets=%d roles=%d", len(cfg.Catalog), len(cfg.Presets), len(cfg.Roles))
	}
}

func TestInternalAIRouterConfigPutScopeAndAudit(t *testing.T) {
	h := newHarness(t, true)
	const path = "/internal/trading/ai-router/config"
	body := `{"preset":"optimal_antigravity"}`

	if rr := internalBridgeCall(t, h, http.MethodPut, path, "tok-123", nil, body); rr.Code != http.StatusForbidden {
		t.Fatalf("PUT without scope: %d", rr.Code)
	}
	if rr := internalBridgeCall(t, h, http.MethodPut, path, "tok-123", map[string]string{"X-Nyx-Mcp-Scope": "read_trades"}, body); rr.Code != http.StatusForbidden {
		t.Fatalf("PUT wrong scope: %d", rr.Code)
	}
	rr := internalBridgeCall(t, h, http.MethodPut, path, "tok-123", map[string]string{"X-Nyx-Mcp-Scope": "read_backtest_proposals"}, body)
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"preset":"optimal_antigravity"`) {
		t.Fatalf("PUT scoped: %d %s", rr.Code, rr.Body.String())
	}
	var actor string
	if err := h.wired.St.DB.QueryRow(`SELECT actor FROM audit WHERE action = 'trading.ai.router.update' ORDER BY rowid DESC LIMIT 1`).Scan(&actor); err != nil || actor != "mcp" {
		t.Fatalf("audit actor %q err=%v", actor, err)
	}
	if rr := internalBridgeCall(t, h, http.MethodPut, path, "tok-123", map[string]string{"X-Nyx-Mcp-Scope": "read_backtest_proposals"}, `{"preset":"nope"}`); rr.Code != http.StatusBadRequest {
		t.Fatalf("PUT invalid preset: %d", rr.Code)
	}
	if rr := internalBridgeCall(t, h, http.MethodDelete, path, "tok-123", nil, ""); rr.Code != http.StatusMethodNotAllowed {
		t.Fatalf("DELETE: %d", rr.Code)
	}
}

func TestInternalTradingFXRequiresTokenAndShape(t *testing.T) {
	h := newHarness(t, true)
	const path = "/internal/trading/fx"

	if rr := internalBridgeCall(t, h, http.MethodGet, path, "", nil, ""); rr.Code != http.StatusUnauthorized {
		t.Fatalf("no token: %d", rr.Code)
	}
	if rr := internalBridgeCall(t, h, http.MethodPut, path, "tok-123", nil, ""); rr.Code != http.StatusMethodNotAllowed {
		t.Fatalf("PUT not allowed: %d", rr.Code)
	}

	// Without a cached snapshot the endpoint reports unavailable, like the public route.
	if rr := internalBridgeCall(t, h, http.MethodGet, path, "tok-123", nil, ""); rr.Code != http.StatusServiceUnavailable {
		t.Fatalf("empty cache: %d", rr.Code)
	}

	fr := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`[{"date":"2026-12-12","base":"USD","quote":"IDR","rate":16350},{"date":"2026-12-12","base":"USD","quote":"EUR","rate":0.85},{"date":"2026-12-12","base":"USD","quote":"GBP","rate":0.75},{"date":"2026-12-12","base":"USD","quote":"AUD","rate":1.5}]`))
	}))
	defer fr.Close()
	target, _ := url.Parse(fr.URL)
	svc := fxrate.New(nil, &http.Client{Transport: rewriteTransport{target: target}, Timeout: 5 * time.Second}, slog.New(slog.DiscardHandler), 0)
	if err := svc.Refresh(context.Background()); err != nil {
		t.Fatal(err)
	}
	h.feat.TradingFX = svc

	rr := internalBridgeCall(t, h, http.MethodGet, path, "tok-123", nil, "")
	var got fxrate.Response
	if rr.Code != http.StatusOK || json.Unmarshal(rr.Body.Bytes(), &got) != nil {
		t.Fatalf("GET fx %d %s", rr.Code, rr.Body.String())
	}
	if got.Base != "USD" || got.USDIDR != 16350 || got.Source != fxrate.SourceFrankfurter || got.Rates["IDR"] != 16350 || got.UpdatedAt == "" || got.UpdatedAtWib == "" {
		t.Fatalf("fx shape: %+v", got)
	}
}
