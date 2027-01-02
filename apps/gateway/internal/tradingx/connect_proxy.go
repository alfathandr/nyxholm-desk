package tradingx

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
)

const (
	defaultMaxConnectTunnels = 32
	defaultTunnelIdleTimeout = 5 * time.Minute
	peerCacheTTL             = 30 * time.Second
)

// ConnectProxy is an allowlisted HTTP CONNECT forward proxy bound strictly to the internal
// Docker backend network so trading-engine (on backend: internal: true) can reach only
// *.exness.com, crypto Level 2 orderbook venues (fapi.binance.com, www.okx.com, api.kraken.com),
// and configured Hermes hosts without direct internet access or proxy_net exposure.
type ConnectProxy struct {
	policy         *egress.Policy
	allowedPorts   map[string]struct{}
	allowPrivate   bool // test-only override for loopback upstreams
	dialTimeout    time.Duration
	keepAlive      time.Duration
	idleTimeout    time.Duration
	semMu          sync.Mutex
	sems           map[string]chan struct{} // open tunnels per engine
	identify       func(token string) (userID string, ok bool)
	identifyEngine func(token string) (userID, accountID string, ok bool)
	supervisor     http.Handler
	log            *slog.Logger

	peerMu          sync.Mutex
	allowedPeerHost string
	cachedPeerIPs   map[netip.Addr]struct{}
	peerCacheExp    time.Time
	lookupNetIP     func(ctx context.Context, network, host string) ([]netip.Addr, error)
	internalHandler http.Handler
}

// NewConnectProxy creates an allowlisted HTTP CONNECT proxy.
// It always allows *.exness.com and default crypto Level 2 orderbook hosts
// (fapi.binance.com, www.okx.com, api.kraken.com) plus any extra hostnames
// (such as configured Hermes hosts).
// Bare "*" wildcards are strictly rejected so open-egress mode can never be enabled.
func NewConnectProxy(log *slog.Logger, extraHosts ...string) *ConnectProxy {
	if log == nil {
		log = slog.New(slog.DiscardHandler)
	}
	hosts := make([]string, 0, 5+len(extraHosts))
	// *.exness-api.com is the alternative host that Exness documents for the same API.
	hosts = append(hosts, "*.exness.com", "*.exness-api.com", "fapi.binance.com", "www.okx.com", "api.kraken.com")
	for _, h := range extraHosts {
		h = strings.TrimSpace(h)
		if h == "" {
			continue
		}
		if strings.Contains(h, "://") {
			if u, err := url.Parse(h); err == nil && u.Hostname() != "" {
				h = u.Hostname()
			}
		}
		h = strings.TrimSuffix(strings.ToLower(strings.TrimSpace(h)), ".")
		if h == "" || h == "*" || strings.Contains(h, "/") {
			log.Warn("ignoring unsafe wildcard or invalid host in trading egress allowlist", "host", h)
			continue
		}
		if strings.HasPrefix(h, "*.") && strings.Count(strings.TrimPrefix(h, "*."), ".") < 1 {
			log.Warn("ignoring top-level wildcard in trading egress allowlist", "host", h)
			continue
		}
		hosts = append(hosts, h)
	}
	return &ConnectProxy{
		policy:       egress.NewPolicy(hosts...),
		allowedPorts: map[string]struct{}{"443": {}},
		dialTimeout:  15 * time.Second,
		keepAlive:    30 * time.Second,
		idleTimeout:  defaultTunnelIdleTimeout,
		sems:         map[string]chan struct{}{},
		log:          log,
		lookupNetIP:  net.DefaultResolver.LookupNetIP,
	}
}

// AllowForTests permits loopback destinations and extra ports inside unit tests.
func (p *ConnectProxy) AllowForTests(ports ...string) *ConnectProxy {
	p.allowPrivate = true
	for _, port := range ports {
		p.allowedPorts[port] = struct{}{}
	}
	return p
}

// SetAllowedPeerHost restricts CONNECT clients exclusively to the resolved IPs of host
// (e.g. "trading-engine" on the internal Docker backend network), blocking peers on proxy_net.
func (p *ConnectProxy) SetAllowedPeerHost(host string) {
	p.peerMu.Lock()
	defer p.peerMu.Unlock()
	p.allowedPeerHost = strings.TrimSpace(host)
	p.cachedPeerIPs = nil
	p.peerCacheExp = time.Time{}
}

// SetIdentify tells the proxy whose engine holds a token. Until it is set nobody may call.
func (p *ConnectProxy) SetIdentify(identify func(token string) (userID string, ok bool)) {
	p.identify = identify
}

// SetIdentifyEngine tells the proxy both the user ID and optional Exness account ID for an engine token.
func (p *ConnectProxy) SetIdentifyEngine(fn func(token string) (userID, accountID string, ok bool)) {
	p.identifyEngine = fn
}

// SetSupervisorHandler serves SupervisorPath, which has a token of its own.
func (p *ConnectProxy) SetSupervisorHandler(h http.Handler) { p.supervisor = h }

// SupervisorPath is where the engine supervisor asks which engines to run.
const SupervisorPath = "/internal/engines/sync"

// SetInternalHandler attaches an internal-only HTTP handler served strictly to authorized
// backend peers (trading-engine) on POST /internal/trading/* paths and the GET/PUT paths in internalBridgeAllowed.
func (p *ConnectProxy) SetInternalHandler(h http.Handler) {
	p.internalHandler = h
}

// NewConnectProxyServer returns an *http.Server tuned for long-lived WebSocket tunnels
// (ReadTimeout/WriteTimeout disabled so hijacked CONNECT streams are never cut short).
func NewConnectProxyServer(addr string, handler http.Handler) *http.Server {
	return &http.Server{
		Addr:              addr,
		Handler:           handler,
		ReadHeaderTimeout: 10 * time.Second,
		ReadTimeout:       0,
		WriteTimeout:      0,
		IdleTimeout:       120 * time.Second,
		MaxHeaderBytes:    16 << 10,
	}
}

// authToken reads the token of an Authorization or Proxy-Authorization header (Bearer, or the Basic password).
func authToken(hdr string) string {
	hdr = strings.TrimSpace(hdr)
	kind, value, _ := strings.Cut(hdr, " ")
	switch strings.ToLower(kind) {
	case "bearer":
		return strings.TrimSpace(value)
	case "basic":
		raw, err := base64.StdEncoding.DecodeString(strings.TrimSpace(value))
		if err != nil {
			return ""
		}
		if _, password, ok := strings.Cut(string(raw), ":"); ok {
			return password
		}
		return string(raw)
	}
	return ""
}

// callerEngine returns the user ID and optional Exness account ID of the calling engine.
func (p *ConnectProxy) callerEngine(hdrs ...string) (string, string, bool) {
	for _, hdr := range hdrs {
		token := authToken(hdr)
		if token == "" {
			continue
		}
		if p.identifyEngine != nil {
			if uid, aid, ok := p.identifyEngine(token); ok {
				return uid, aid, true
			}
		}
		if p.identify != nil {
			if id, ok := p.identify(token); ok {
				return id, "", true
			}
		}
	}
	return "", "", false
}

// caller returns the owner of the calling engine, and false when no header carries a valid token.
func (p *ConnectProxy) caller(hdrs ...string) (string, bool) {
	uid, _, ok := p.callerEngine(hdrs...)
	return uid, ok
}

// tunnels is the semaphore of one engine, so a busy engine cannot take the tunnels of the others.
func (p *ConnectProxy) tunnels(id string) chan struct{} {
	p.semMu.Lock()
	defer p.semMu.Unlock()
	sem, ok := p.sems[id]
	if !ok {
		sem = make(chan struct{}, defaultMaxConnectTunnels)
		p.sems[id] = sem
	}
	return sem
}

// Forget removes a deleted user's tunnel semaphore so the map stays bounded.
func (p *ConnectProxy) Forget(id string) {
	p.semMu.Lock()
	delete(p.sems, id)
	p.semMu.Unlock()
}

func (p *ConnectProxy) peerAllowed(ctx context.Context, remoteAddr string) bool {
	p.peerMu.Lock()
	peerHost := p.allowedPeerHost
	now := time.Now()
	cached := p.cachedPeerIPs
	validCache := cached != nil && now.Before(p.peerCacheExp)
	lookup := p.lookupNetIP
	p.peerMu.Unlock()

	if peerHost == "" {
		return true
	}

	hostStr, _, err := net.SplitHostPort(remoteAddr)
	if err != nil {
		hostStr = remoteAddr
	}
	peerIP, err := netip.ParseAddr(strings.TrimSpace(hostStr))
	if err != nil {
		return false
	}
	peerIP = peerIP.Unmap()

	if validCache {
		if _, ok := cached[peerIP]; ok {
			return true
		}
	}

	// Re-resolve in case Docker reassigned trading-engine's container IP on restart.
	resolveCtx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	addrs, err := lookup(resolveCtx, "ip", peerHost)
	if err != nil || len(addrs) == 0 {
		return false
	}
	fresh := make(map[netip.Addr]struct{}, len(addrs))
	for _, a := range addrs {
		fresh[a.Unmap()] = struct{}{}
	}

	p.peerMu.Lock()
	p.cachedPeerIPs = fresh
	p.peerCacheExp = time.Now().Add(peerCacheTTL)
	p.peerMu.Unlock()

	_, ok := fresh[peerIP]
	return ok
}

// TargetAllowed checks host allowlist, rejects raw IP literals, and enforces port allowlist.
func (p *ConnectProxy) TargetAllowed(authority string) (host, port string, err error) {
	host, port, err = net.SplitHostPort(authority)
	if err != nil || host == "" || port == "" {
		return "", "", errors.New("invalid CONNECT authority")
	}
	// Reject raw IP literals so callers must go through hostname allowlist + DNS check.
	if _, parseErr := netip.ParseAddr(host); parseErr == nil {
		return "", "", errors.New("raw IP targets are forbidden")
	}
	if _, ok := p.allowedPorts[port]; !ok {
		return "", "", fmt.Errorf("port %s not allowed", port)
	}
	if !p.policy.HostAllowed(host) {
		return "", "", fmt.Errorf("host %q not in allowlist", host)
	}
	return host, port, nil
}

func (p *ConnectProxy) dialUpstream(ctx context.Context, addr string) (net.Conn, error) {
	dialer := &net.Dialer{
		Timeout:   p.dialTimeout,
		KeepAlive: p.keepAlive,
		Control: func(_, ipAddr string, _ syscall.RawConn) error {
			if p.allowPrivate {
				return nil
			}
			ap, err := netip.ParseAddrPort(ipAddr)
			if err != nil {
				return fmt.Errorf("%w: unparsable address", egress.ErrBlocked)
			}
			if egress.IPBlocked(ap.Addr()) {
				return fmt.Errorf("%w: private or reserved address", egress.ErrBlocked)
			}
			return nil
		},
	}
	return dialer.DialContext(ctx, "tcp", addr)
}

// internalBridgeAllowed lists the method and path pairs forwarded to the peer-verified internal trading bridge.
func internalBridgeAllowed(method, path string) bool {
	switch method {
	case http.MethodPost:
		return true
	case http.MethodGet:
		return strings.HasPrefix(path, "/internal/trading/accounts/") ||
			path == "/internal/trading/events" || strings.HasPrefix(path, "/internal/trading/events/") ||
			path == "/internal/trading/ai-router/config" || path == "/internal/trading/fx"
	case http.MethodPut:
		return path == "/internal/trading/ai-router/config"
	}
	return false
}

// ServeHTTP handles HTTP CONNECT tunnels and peer-authorized internal trading bridge requests.
func (p *ConnectProxy) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if p.supervisor != nil && r.URL.Path == SupervisorPath && r.Method != http.MethodConnect {
		if !p.peerAllowed(r.Context(), r.RemoteAddr) {
			http.Error(w, "peer not authorized", http.StatusForbidden)
			return
		}
		p.supervisor.ServeHTTP(w, r)
		return
	}
	if internalBridgeAllowed(r.Method, r.URL.Path) && p.internalHandler != nil && strings.HasPrefix(r.URL.Path, "/internal/trading/") {
		if !p.peerAllowed(r.Context(), r.RemoteAddr) {
			p.log.Warn("trading internal peer rejected", "remote", r.RemoteAddr, "path", r.URL.Path)
			http.Error(w, "peer not authorized", http.StatusForbidden)
			return
		}
		uid, aid, ok := p.callerEngine(r.Header.Get("Authorization"), r.Header.Get("Proxy-Authorization"))
		if !ok {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		ctx := owner.With(r.Context(), uid)
		if aid != "" {
			ctx = owner.WithAccount(ctx, aid)
		}
		p.internalHandler.ServeHTTP(w, r.WithContext(ctx))
		return
	}

	if r.Method != http.MethodConnect {
		w.Header().Set("Allow", http.MethodConnect)
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}

	if !p.peerAllowed(r.Context(), r.RemoteAddr) {
		p.log.Warn("trading egress CONNECT peer rejected", "remote", r.RemoteAddr)
		http.Error(w, "peer not authorized", http.StatusForbidden)
		return
	}

	uid, aid, ok := p.callerEngine(r.Header.Get("Proxy-Authorization"))
	if !ok {
		w.Header().Set("Proxy-Authenticate", `Basic realm="nyxholm-trading-egress"`)
		http.Error(w, "proxy authentication required", http.StatusProxyAuthRequired)
		return
	}
	id := uid
	if aid != "" {
		id = aid
	}

	host, port, err := p.TargetAllowed(r.Host)
	if err != nil {
		p.log.Warn("trading egress CONNECT denied", "target", r.Host, "reason", err.Error())
		http.Error(w, "destination not allowed", http.StatusForbidden)
		return
	}

	sem := p.tunnels(id)
	select {
	case sem <- struct{}{}:
		defer func() { <-sem }()
	default:
		http.Error(w, "too many active egress tunnels", http.StatusServiceUnavailable)
		return
	}

	target := net.JoinHostPort(host, port)
	upstream, err := p.dialUpstream(r.Context(), target)
	if err != nil {
		code := http.StatusBadGateway
		if errors.Is(err, egress.ErrBlocked) {
			code = http.StatusForbidden
		}
		p.log.Warn("trading egress CONNECT dial failed", "target", target, "err", err)
		http.Error(w, "upstream dial failed", code)
		return
	}
	defer func() { _ = upstream.Close() }()

	// Disable HTTP read/write timeouts before hijacking so long-lived Exness WebSockets stay open.
	rc := http.NewResponseController(w)
	_ = rc.SetReadDeadline(time.Time{})
	_ = rc.SetWriteDeadline(time.Time{})

	clientConn, bufRW, err := rc.Hijack()
	if err != nil {
		p.log.Error("trading egress CONNECT hijack failed", "err", err)
		http.Error(w, "hijack unsupported", http.StatusInternalServerError)
		return
	}
	defer func() { _ = clientConn.Close() }()

	_ = clientConn.SetDeadline(time.Time{})
	enableTCPKeepAlive(clientConn, p.keepAlive)
	enableTCPKeepAlive(upstream, p.keepAlive)

	if _, err := io.WriteString(clientConn, "HTTP/1.1 200 Connection Established\r\n\r\n"); err != nil {
		return
	}

	wrappedClient := &idleTimeoutConn{Conn: clientConn, idle: p.idleTimeout}
	wrappedUpstream := &idleTimeoutConn{Conn: upstream, idle: p.idleTimeout}

	var wg sync.WaitGroup
	wg.Add(2)

	// Client -> Upstream (drain any buffered bytes from Hijack first)
	go func() {
		defer wg.Done()
		var reader io.Reader = wrappedClient
		if bufRW != nil && bufRW.Reader.Buffered() > 0 {
			reader = io.MultiReader(bufRW.Reader, wrappedClient)
		}
		_, _ = io.Copy(wrappedUpstream, reader)
		closeWrite(upstream)
	}()

	// Upstream -> Client
	go func() {
		defer wg.Done()
		_, _ = io.Copy(wrappedClient, wrappedUpstream)
		closeWrite(clientConn)
	}()

	wg.Wait()
}

type idleTimeoutConn struct {
	net.Conn
	idle time.Duration
}

func (c *idleTimeoutConn) Read(b []byte) (int, error) {
	if c.idle > 0 {
		_ = c.Conn.SetReadDeadline(time.Now().Add(c.idle))
	}
	return c.Conn.Read(b)
}

func (c *idleTimeoutConn) Write(b []byte) (int, error) {
	if c.idle > 0 {
		_ = c.Conn.SetWriteDeadline(time.Now().Add(c.idle))
	}
	return c.Conn.Write(b)
}

func enableTCPKeepAlive(c net.Conn, period time.Duration) {
	if tc, ok := c.(*net.TCPConn); ok {
		_ = tc.SetKeepAlive(true)
		_ = tc.SetKeepAlivePeriod(period)
	}
}

func closeWrite(c net.Conn) {
	if cw, ok := c.(interface{ CloseWrite() error }); ok {
		_ = cw.CloseWrite()
	}
}
