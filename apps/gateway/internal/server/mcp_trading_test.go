package server

import (
	"bufio"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

type mcpSeen struct {
	mu   sync.Mutex
	last http.Header
	body string
	path string
}

func (s *mcpSeen) get() (http.Header, string, string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.last, s.body, s.path
}

func mcpEngine(t *testing.T, seen *mcpSeen, release chan struct{}) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/healthz" {
			_, _ = w.Write([]byte(`{"status":"ok"}`))
			return
		}
		b, _ := io.ReadAll(r.Body)
		seen.mu.Lock()
		seen.last, seen.body, seen.path = r.Header.Clone(), string(b), r.URL.Path
		seen.mu.Unlock()
		switch {
		case r.Method == http.MethodGet:
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: {\"n\":1}\n\n"))
			w.(http.Flusher).Flush()
			select {
			case <-release:
			case <-r.Context().Done():
				return
			}
			_, _ = w.Write([]byte("data: {\"apiKey\":\"SECRET-1\",\"n\":2}\n\n"))
		case strings.Contains(string(b), "leak"):
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("Mcp-Session-Id", "sess-1")
			_, _ = w.Write([]byte(`{"jsonrpc":"2.0","id":1,"result":{"apiKey":"K-123","apiSecret":"S-456","phone":"+6281234567890","note":"tok nyx_mcp_ABCDEFGH1234 end","keep":"ok"}}`))
		default:
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"jsonrpc":"2.0","id":1,"result":{"tools":[]}}`))
		}
	}))
	t.Cleanup(srv.Close)
	return srv
}

func mcpReq(t *testing.T, method, url, token, body string, hdr map[string]string) *http.Response {
	t.Helper()
	req, _ := http.NewRequest(method, url+"/mcp/trading", strings.NewReader(body))
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	for k, v := range hdr {
		req.Header.Set(k, v)
	}
	res, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	return res
}

func TestTradingMCPTokensAndProxy(t *testing.T) {
	seen := &mcpSeen{}
	engine := mcpEngine(t, seen, make(chan struct{}))
	h := newTradingHarness(t, engine.URL)
	_, access := h.onboard()

	// Admin endpoints require a session.
	if r := h.do("GET", "/v1/trading/mcp/tokens", nil, nil); r.status != 401 {
		t.Fatalf("unauthenticated list: %d", r.status)
	}
	cr := h.do("POST", "/v1/trading/mcp/tokens", map[string]any{"name": "Claude", "scope": "read_backtest_proposals"}, bearer(access))
	if cr.status != 201 {
		t.Fatalf("create: %d %s", cr.status, cr.body)
	}
	plain, _ := cr.json(t)["token"].(string)
	info := cr.json(t)["tokenInfo"].(map[string]any)
	id := info["id"].(string)
	if !strings.HasPrefix(plain, "nyx_mcp_") {
		t.Fatalf("token %q", plain)
	}
	if bad := h.do("POST", "/v1/trading/mcp/tokens", map[string]any{"name": "x", "scope": "root"}, bearer(access)); bad.status != 400 {
		t.Fatalf("bad scope: %d", bad.status)
	}
	ls := h.do("GET", "/v1/trading/mcp/tokens", nil, bearer(access))
	if ls.status != 200 || strings.Contains(string(ls.body), plain) || strings.Contains(string(ls.body), "token_hash") || strings.Contains(string(ls.body), plain[8:]) {
		t.Fatalf("list leaked secret: %d %s", ls.status, ls.body)
	}

	// Missing / invalid token.
	for _, tok := range []string{"", "nyx_mcp_" + strings.Repeat("a", 40), "bogus"} {
		res := mcpReq(t, "POST", h.srv.URL, tok, `{}`, nil)
		_ = res.Body.Close()
		if res.StatusCode != 401 || !strings.HasPrefix(res.Header.Get("WWW-Authenticate"), "Bearer") {
			t.Fatalf("token %q: %d %q", tok, res.StatusCode, res.Header.Get("WWW-Authenticate"))
		}
	}

	// Valid call: scope forwarded, client X-Nyx-* stripped, MCP headers forwarded, no Origin needed.
	res := mcpReq(t, "POST", h.srv.URL, plain, `{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_price"}}`, map[string]string{
		"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "Mcp-Session-Id": "abc",
		"MCP-Protocol-Version": "2025-06-18", "X-Nyx-Mcp-Scope": "root", "X-Nyx-Mcp-Token-Id": "evil", "X-Nyx-Other": "1",
	})
	_, _ = io.Copy(io.Discard, res.Body)
	_ = res.Body.Close()
	if res.StatusCode != 200 {
		t.Fatalf("proxy: %d", res.StatusCode)
	}
	hd, body, path := seen.get()
	if path != "/mcp/trading" || !strings.Contains(body, "get_price") {
		t.Fatalf("engine saw %s %s", path, body)
	}
	if hd.Get("X-Nyx-Mcp-Scope") != "read_backtest_proposals" || hd.Get("X-Nyx-Mcp-Token-Id") != id || hd.Get("X-Nyx-Other") != "" {
		t.Fatalf("headers %v", hd)
	}
	if hd.Get("Mcp-Session-Id") != "abc" || hd.Get("MCP-Protocol-Version") != "2025-06-18" || hd.Get("Authorization") != "" {
		t.Fatalf("forwarded headers %v", hd)
	}

	// Redaction of JSON responses; session id header returned.
	res = mcpReq(t, "POST", h.srv.URL, plain, `{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"leak"}}`, nil)
	b, _ := io.ReadAll(res.Body)
	_ = res.Body.Close()
	for _, bad := range []string{"K-123", "S-456", "6281234567890", "ABCDEFGH1234"} {
		if strings.Contains(string(b), bad) {
			t.Fatalf("leaked %q: %s", bad, b)
		}
	}
	if !strings.Contains(string(b), "[disamarkan]") || !strings.Contains(string(b), `"keep":"ok"`) || res.Header.Get("Mcp-Session-Id") != "sess-1" {
		t.Fatalf("redacted body %s hdr %v", b, res.Header)
	}

	// Status endpoint + call log.
	st := h.do("GET", "/v1/trading/mcp/status", nil, bearer(access))
	sj := st.json(t)
	if st.status != 200 || sj["url"] != appOr+"/mcp/trading" || sj["serverReachable"] != true || sj["tokens"].(float64) != 1 {
		t.Fatalf("status %d %s", st.status, st.body)
	}
	calls := sj["recentCalls"].([]any)
	if len(calls) != 2 || calls[1].(map[string]any)["tool"] != "get_price" || calls[1].(map[string]any)["method"] != "tools/call" {
		t.Fatalf("calls %v", calls)
	}
	ti := h.do("GET", "/v1/trading/mcp/tokens", nil, bearer(access)).json(t)["tokens"].([]any)[0].(map[string]any)
	if ti["callCount"].(float64) != 2 || ti["lastUsedAt"].(float64) == 0 {
		t.Fatalf("usage %v", ti)
	}

	// Revoke -> 401.
	if rv := h.do("POST", "/v1/trading/mcp/tokens/"+id+"/revoke", nil, bearer(access)); rv.status != 200 {
		t.Fatalf("revoke %d %s", rv.status, rv.body)
	}
	res = mcpReq(t, "POST", h.srv.URL, plain, `{}`, nil)
	_ = res.Body.Close()
	if res.StatusCode != 401 {
		t.Fatalf("revoked token: %d", res.StatusCode)
	}
}

func TestTradingMCPSSEStreamsAndRedacts(t *testing.T) {
	seen := &mcpSeen{}
	release := make(chan struct{})
	engine := mcpEngine(t, seen, release)
	h := newTradingHarness(t, engine.URL)
	_, access := h.onboard()
	plain, _ := h.do("POST", "/v1/trading/mcp/tokens", map[string]any{"name": "s", "scope": "read_only"}, bearer(access)).json(t)["token"].(string)

	res := mcpReq(t, "GET", h.srv.URL, plain, "", map[string]string{"Accept": "text/event-stream", "Last-Event-ID": "7"})
	defer func() { _ = res.Body.Close() }()
	if res.StatusCode != 200 || !strings.HasPrefix(res.Header.Get("Content-Type"), "text/event-stream") {
		t.Fatalf("sse: %d %q", res.StatusCode, res.Header.Get("Content-Type"))
	}
	rd := bufio.NewReader(res.Body)
	got := make(chan string, 1)
	go func() { l, _ := rd.ReadString('\n'); got <- l }()
	select {
	case l := <-got:
		if l != "data: {\"n\":1}\n" {
			t.Fatalf("first line %q", l)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("first event was not flushed before the stream ended")
	}
	if hd, _, _ := seen.get(); hd.Get("Last-Event-ID") != "7" || hd.Get("X-Nyx-Mcp-Scope") != "read_only" {
		t.Fatalf("headers %v", hd)
	}
	close(release)
	rest, _ := io.ReadAll(rd)
	if strings.Contains(string(rest), "SECRET-1") || !strings.Contains(string(rest), "[disamarkan]") || !strings.Contains(string(rest), `"n":2`) {
		t.Fatalf("sse redaction: %q", rest)
	}
}

func TestTradingMCPRateLimit(t *testing.T) {
	seen := &mcpSeen{}
	engine := mcpEngine(t, seen, make(chan struct{}))
	h := newTradingHarness(t, engine.URL)
	_, access := h.onboard()
	plain, _ := h.do("POST", "/v1/trading/mcp/tokens", map[string]any{"name": "r", "scope": "read_only"}, bearer(access)).json(t)["token"].(string)
	h.feat.MCPTokens.RateLimit = 5
	var last int
	for i := 0; i < 6; i++ {
		res := mcpReq(t, "POST", h.srv.URL, plain, `{"jsonrpc":"2.0","id":1,"method":"ping"}`, nil)
		_ = res.Body.Close()
		last = res.StatusCode
		if i < 5 && last != 200 {
			t.Fatalf("call %d: %d", i, last)
		}
	}
	if last != 429 {
		t.Fatalf("expected 429, got %d", last)
	}
}
