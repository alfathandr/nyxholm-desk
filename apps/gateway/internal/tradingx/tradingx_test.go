package tradingx

import (
	"bufio"
	"context"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"strings"
	"testing"
	"time"

	"github.com/coder/websocket"
)

func TestConnectProxyAllowlistPolicy(t *testing.T) {
	p := NewConnectProxy(slog.New(slog.DiscardHandler), "https://hermes-api.alfathandr.tech/v1")

	allowed := []string{
		"api.exness.com:443",
		"ap-4decef67.exness.com:443",
		"api.exness-api.com:443",
		"hermes-api.alfathandr.tech:443",
	}
	for _, target := range allowed {
		if _, _, err := p.TargetAllowed(target); err != nil {
			t.Fatalf("expected %s to be allowed, got %v", target, err)
		}
	}

	denied := []string{
		"exness.com:443",      // apex not matched by *.exness.com
		"evil-exness.com:443", // suffix spoof
		"evil-exness-api.com:443",
		"google.com:443",      // unlisted public domain
		"api.exness.com:80",   // non-443 port blocked
		"127.0.0.1:443",       // raw loopback IP blocked
		"10.0.0.1:443",        // raw RFC1918 IP blocked
		"169.254.169.254:443", // cloud metadata IP blocked
		"localhost:443",       // localhost blocked
		"trading-engine:8090", // internal service blocked
		"not-a-host-port",     // malformed authority
	}
	for _, target := range denied {
		if _, _, err := p.TargetAllowed(target); err == nil {
			t.Fatalf("expected %s to be denied", target)
		}
	}

	// Non-CONNECT HTTP methods must be rejected with 405
	req := httptest.NewRequest(http.MethodGet, "https://api.exness.com/", nil)
	rec := httptest.NewRecorder()
	p.ServeHTTP(rec, req)
	if rec.Code != http.StatusMethodNotAllowed {
		t.Fatalf("non-CONNECT status: got %d, want 405", rec.Code)
	}

	// Disallowed CONNECT target must return 403
	req2 := httptest.NewRequest(http.MethodConnect, "http://evil.com:443", nil)
	req2.Host = "evil.com:443"
	req2.Header.Set("Proxy-Authorization", "Bearer tok")
	p.SetIdentify(func(token string) (string, bool) { return "u1", token == "tok" })
	rec2 := httptest.NewRecorder()
	p.ServeHTTP(rec2, req2)
	if rec2.Code != http.StatusForbidden {
		t.Fatalf("disallowed CONNECT status: got %d, want 403", rec2.Code)
	}
}

func TestConnectProxyTunnelFullDuplex(t *testing.T) {
	// Echo TCP server representing an allowlisted upstream WebSocket/TLS endpoint
	echoLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = echoLn.Close() }()
	go func() {
		for {
			c, err := echoLn.Accept()
			if err != nil {
				return
			}
			go func(conn net.Conn) {
				defer func() { _ = conn.Close() }()
				_, _ = io.Copy(conn, conn)
			}(c)
		}
	}()

	_, echoPort, _ := net.SplitHostPort(echoLn.Addr().String())
	p := NewConnectProxy(slog.New(slog.DiscardHandler), "localhost").AllowForTests(echoPort)
	p.SetIdentify(func(token string) (string, bool) { return "u1", token == "tok" })
	proxySrv := httptest.NewServer(p)
	defer proxySrv.Close()

	// Connect raw TCP to proxy and issue HTTP CONNECT
	conn, err := net.DialTimeout("tcp", strings.TrimPrefix(proxySrv.URL, "http://"), 3*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = conn.Close() }()

	_, err = io.WriteString(conn, "CONNECT localhost:"+echoPort+" HTTP/1.1\r\nHost: localhost:"+echoPort+"\r\nProxy-Authorization: Basic dTE6dG9r\r\n\r\n")
	if err != nil {
		t.Fatal(err)
	}
	br := bufio.NewReader(conn)
	statusLine, err := br.ReadString('\n')
	if err != nil || !strings.Contains(statusLine, "200") {
		t.Fatalf("CONNECT handshake failed: %q err=%v", statusLine, err)
	}
	// Consume blank line ending headers
	if _, err := br.ReadString('\n'); err != nil {
		t.Fatal(err)
	}

	// Verify bidirectional tunnel echo
	msg := "exness-xauusd-tick-payload\n"
	if _, err := io.WriteString(conn, msg); err != nil {
		t.Fatal(err)
	}
	got, err := br.ReadString('\n')
	if err != nil || got != msg {
		t.Fatalf("tunnel echo mismatch: got %q err=%v", got, err)
	}
}

func TestWSTicketSingleUseExpiryAndRelay(t *testing.T) {
	// Fake upstream trading-engine WebSocket server
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/trading/ws" {
			http.NotFound(w, r)
			return
		}
		c, err := websocket.Accept(w, r, nil)
		if err != nil {
			return
		}
		defer func() { _ = c.CloseNow() }()
		_ = c.Write(r.Context(), websocket.MessageText, []byte(`{"type":"tick","bid":"2650.00"}`))
		typ, msg, err := c.Read(r.Context())
		if err == nil {
			_ = c.Write(r.Context(), typ, msg)
		}
	}))
	defer upstream.Close()

	svc, err := NewService(upstream.URL, upstream.Client())
	if err != nil {
		t.Fatal(err)
	}

	// Expired ticket fails
	now := time.Now()
	svc.now = func() time.Time { return now }
	expiredTok, _, err := svc.IssueTicket(t.Context(), "sess-1")
	if err != nil {
		t.Fatal(err)
	}
	svc.now = func() time.Time { return now.Add(ticketTTL + time.Second) }
	if _, ok := svc.RedeemTicket(expiredTok); ok {
		t.Fatal("expired ticket must be rejected")
	}

	// Valid ticket works once and rejects replay
	svc.now = time.Now
	tok, _, err := svc.IssueTicket(t.Context(), "sess-valid")
	if err != nil {
		t.Fatal(err)
	}

	wsProxy := httptest.NewServer(&WSHandler{
		Svc:          svc,
		SessionValid: func(_ context.Context, s string) bool { return s == "sess-valid" },
		OriginHosts:  []string{"app.alfathandr.tech"},
	})
	defer wsProxy.Close()

	wsURL := "ws" + strings.TrimPrefix(wsProxy.URL, "http") + "/v1/trading/ws?ticket=" + tok
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	// Bad Origin must be rejected
	if _, resp, err := websocket.Dial(ctx, wsURL, &websocket.DialOptions{
		HTTPHeader: http.Header{"Origin": {"https://evil.example"}},
	}); err == nil || (resp != nil && resp.StatusCode == http.StatusSwitchingProtocols) {
		t.Fatalf("bad origin must be rejected")
	}

	// Re-issue ticket since the first attempt redeemed it before Accept
	tok2, _, err := svc.IssueTicket(t.Context(), "sess-valid")
	if err != nil {
		t.Fatal(err)
	}
	wsURL2 := "ws" + strings.TrimPrefix(wsProxy.URL, "http") + "/v1/trading/ws?ticket=" + tok2
	conn, _, err := websocket.Dial(ctx, wsURL2, &websocket.DialOptions{
		HTTPHeader: http.Header{"Origin": {"https://app.alfathandr.tech"}},
	})
	if err != nil {
		t.Fatalf("valid ws dial failed: %v", err)
	}
	defer func() { _ = conn.CloseNow() }()

	_, first, err := conn.Read(ctx)
	if err != nil || !strings.Contains(string(first), "2650.00") {
		t.Fatalf("expected initial tick relay, got %q err=%v", string(first), err)
	}

	// Replay of tok2 must be rejected with 401
	if _, resp, err := websocket.Dial(ctx, wsURL2, &websocket.DialOptions{
		HTTPHeader: http.Header{"Origin": {"https://app.alfathandr.tech"}},
	}); err == nil || resp == nil || resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("replayed ticket must fail with 401, got resp=%v err=%v", resp, err)
	}
}

func TestConnectProxyIsolationWildcardRejectionAndWSConnectionCap(t *testing.T) {
	// 1. [H-03] Bare "*" and top-level "*.com" wildcards MUST be ignored/rejected by NewConnectProxy
	p := NewConnectProxy(slog.New(slog.DiscardHandler), "*", "*.com")
	if _, _, err := p.TargetAllowed("google.com:443"); err == nil {
		t.Fatal("wildcard '*' must never enable open egress to google.com:443")
	}
	if _, _, err := p.TargetAllowed("api.exness.com:443"); err != nil {
		t.Fatalf("*.exness.com must still be allowed: %v", err)
	}

	// 2. [H-03] Peer IP isolation: only resolved trading-engine peer IP is allowed; proxy_net peer gets 403
	p.lookupNetIP = func(_ context.Context, _, host string) ([]netip.Addr, error) {
		if host == "trading-engine" {
			return []netip.Addr{netip.MustParseAddr("172.20.0.5")}, nil
		}
		return nil, nil
	}
	p.SetAllowedPeerHost("trading-engine")

	unauthPeerReq := httptest.NewRequest(http.MethodConnect, "http://api.exness.com:443", nil)
	unauthPeerReq.Host = "api.exness.com:443"
	unauthPeerReq.RemoteAddr = "172.19.0.9:51234" // e.g. compromised container on proxy_net
	unauthRec := httptest.NewRecorder()
	p.ServeHTTP(unauthRec, unauthPeerReq)
	if unauthRec.Code != http.StatusForbidden {
		t.Fatalf("unauthorized peer IP must receive 403, got %d", unauthRec.Code)
	}

	// 3. [H-03] Proxy-Authorization returns 407 on missing/wrong token
	p.SetIdentify(func(token string) (string, bool) { return "u1", token == "egress-shared-token" })
	authPeerReq := httptest.NewRequest(http.MethodConnect, "http://evil.com:443", nil)
	authPeerReq.Host = "evil.com:443"
	authPeerReq.RemoteAddr = "172.20.0.5:51235" // authorized trading-engine IP, missing token
	noTokRec := httptest.NewRecorder()
	p.ServeHTTP(noTokRec, authPeerReq)
	if noTokRec.Code != http.StatusProxyAuthRequired {
		t.Fatalf("missing Proxy-Authorization must receive 407, got %d", noTokRec.Code)
	}

	authPeerReq.Header.Set("Proxy-Authorization", "Bearer egress-shared-token")
	withTokRec := httptest.NewRecorder()
	p.ServeHTTP(withTokRec, authPeerReq)
	// Passes peer + proxy auth and reaches destination allowlist (403 destination not allowed)
	if withTokRec.Code != http.StatusForbidden {
		t.Fatalf("valid Proxy-Authorization must reach destination check (403), got %d", withTokRec.Code)
	}

	// 4. [M-03] Cap active WS tickets (<= maxActiveTickets) & concurrent WS connections (429 when full)
	svc, err := NewService("http://127.0.0.1:8090", nil)
	if err != nil {
		t.Fatal(err)
	}
	for i := range maxActiveTickets + 15 {
		if _, _, ierr := svc.IssueTicket(t.Context(), "sess-"+string(rune('a'+(i%26)))); ierr != nil {
			t.Fatal(ierr)
		}
	}
	svc.mu.Lock()
	ticketCount := len(svc.tickets)
	svc.mu.Unlock()
	if ticketCount > maxActiveTickets {
		t.Fatalf("ticket map exceeded cap: got %d > %d", ticketCount, maxActiveTickets)
	}

	// Open connections up to the cap and verify 9th connection receives 429 Too Many Requests
	for range defaultMaxWSClients {
		if _, ok := svc.acquireWS(""); !ok {
			t.Fatal("a connection below the cap was refused")
		}
	}
	tok, _, _ := svc.IssueTicket(t.Context(), "sess-cap")
	wsHandler := &WSHandler{Svc: svc}
	wsReq := httptest.NewRequest(http.MethodGet, "/v1/trading/ws?ticket="+tok, nil)
	wsRec := httptest.NewRecorder()
	wsHandler.ServeHTTP(wsRec, wsReq)
	if wsRec.Code != http.StatusTooManyRequests {
		t.Fatalf("saturated WS semaphore must return 429, got %d", wsRec.Code)
	}
	// Another user is not affected, neither by open connections nor by tickets.
	if release, ok := svc.acquireWS("u2"); !ok {
		t.Fatal("the cap must count per user")
	} else {
		release()
	}
}

func TestConnectProxyDefaultCryptoOrderBookAllowlist(t *testing.T) {
	// Zero-config proxy (no extraHosts) must allow crypto Level 2 orderbook hosts on 443.
	p := NewConnectProxy(slog.New(slog.DiscardHandler))

	allowed := []string{
		"fapi.binance.com:443",
		"www.okx.com:443",
		"api.kraken.com:443",
	}
	for _, target := range allowed {
		if _, _, err := p.TargetAllowed(target); err != nil {
			t.Fatalf("expected default crypto orderbook host %s to be allowed, got %v", target, err)
		}
	}

	denied := []string{
		"fapi.binance.com:80",
		"www.okx.com:8080",
		"api.kraken.com:80",
		"binance.com:443",
		"evil-fapi.binance.com:443",
		"api.coinbase.com:443",
		"example.com:443",
	}
	for _, target := range denied {
		if _, _, err := p.TargetAllowed(target); err == nil {
			t.Fatalf("expected %s to be denied", target)
		}
	}
}
