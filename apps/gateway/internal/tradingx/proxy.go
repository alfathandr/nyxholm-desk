package tradingx

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"

	"github.com/coder/websocket"
)

const (
	ticketTTL           = 30 * time.Second
	maxActiveTickets    = 64
	defaultMaxWSClients = 8
	maxWSMessage        = 1 << 20
)

// UpstreamProblem carries an error response returned by apps/trading-engine.
type UpstreamProblem struct {
	Status int
	Code   string
	Title  string
	Detail string
	// Raw is the upstream problem body when it is a JSON object, so callers that need the
	// structured fields (errors, allowed values) can pass it through unchanged.
	Raw json.RawMessage
}

// newUpstreamProblem builds a problem from an upstream error response. `detail` may be a string
// or a structured value (FastAPI validation lists, python-bot error lists): a non-string detail
// no longer discards the whole body, it is rendered as compact JSON.
func newUpstreamProblem(status int, raw []byte) *UpstreamProblem {
	up := &UpstreamProblem{
		Status: status,
		Code:   "trading_upstream_error",
		Title:  http.StatusText(status),
	}
	var p struct {
		Code   string          `json:"code"`
		Title  string          `json:"title"`
		Detail json.RawMessage `json:"detail"`
	}
	if json.Unmarshal(raw, &p) != nil {
		return up
	}
	if p.Code != "" {
		up.Code = p.Code
	}
	if p.Title != "" {
		up.Title = p.Title
	}
	if len(p.Detail) > 0 && string(p.Detail) != "null" {
		var str string
		if json.Unmarshal(p.Detail, &str) == nil {
			up.Detail = str
		} else {
			up.Detail = string(p.Detail)
		}
	}
	up.Raw = json.RawMessage(append([]byte(nil), raw...))
	return up
}

func (e *UpstreamProblem) Error() string {
	if e.Detail != "" {
		return fmt.Sprintf("trading-engine HTTP %d (%s): %s", e.Status, e.Code, e.Detail)
	}
	return fmt.Sprintf("trading-engine HTTP %d (%s): %s", e.Status, e.Code, e.Title)
}

type wsTicket struct {
	sessionID string
	expiresAt time.Time
}

// Service proxies authenticated REST, SSE, and WebSocket traffic to apps/trading-engine
// over the internal Docker backend network.
type Service struct {
	baseURL    *url.URL
	httpClient *http.Client
	longClient *http.Client
	sseClient  *http.Client
	wsSem      chan struct{}

	mu      sync.Mutex
	tickets map[string]wsTicket
	now     func() time.Time
}

// NewService constructs a proxy service pointing strictly at baseURL (e.g. http://trading-engine:8090).
func NewService(baseURL string, httpClient *http.Client) (*Service, error) {
	u, err := url.Parse(strings.TrimRight(strings.TrimSpace(baseURL), "/"))
	if err != nil || u.Scheme == "" || u.Host == "" {
		return nil, fmt.Errorf("invalid trading engine URL: %q", baseURL)
	}
	if u.Scheme != "http" && u.Scheme != "https" {
		return nil, fmt.Errorf("unsupported trading engine scheme: %q", u.Scheme)
	}
	hc := httpClient
	if hc == nil {
		hc = &http.Client{Timeout: 30 * time.Second}
	}
	longTimeout := 120 * time.Second
	if hc.Timeout > longTimeout {
		longTimeout = hc.Timeout
	}
	lc := &http.Client{
		Transport: hc.Transport,
		Timeout:   longTimeout,
	}
	sse := &http.Client{
		Transport: hc.Transport,
		Timeout:   0, // SSE stream must not time out mid-conversation
	}
	return &Service{
		baseURL:    u,
		httpClient: hc,
		longClient: lc,
		sseClient:  sse,
		wsSem:      make(chan struct{}, defaultMaxWSClients),
		tickets:    map[string]wsTicket{},
		now:        time.Now,
	}, nil
}

// Health probes GET /healthz on trading-engine.
func (s *Service) Health(ctx context.Context) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, s.baseURL.String()+"/healthz", nil)
	if err != nil {
		return err
	}
	resp, err := s.httpClient.Do(req) // #nosec G704 -- configured internal trading-engine URL
	if err != nil {
		return err
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("healthz status %d", resp.StatusCode)
	}
	return nil
}

// ForwardJSON sends a JSON REST request to trading-engine and decodes the response into out.
// External X-Nyx-* headers are never forwarded;
func (s *Service) ForwardJSON(
	ctx context.Context,
	method string,
	pathAndQuery string,
	body any,
	idempotencyKey string,
	out any,
) (int, error) {
	var bodyReader io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return 0, err
		}
		bodyReader = bytes.NewReader(raw)
	}

	target := s.baseURL.String() + pathAndQuery
	req, err := http.NewRequestWithContext(ctx, method, target, bodyReader)
	if err != nil {
		return 0, err
	}
	req.Header.Set("Accept", "application/json")
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if idempotencyKey != "" {
		req.Header.Set("Idempotency-Key", idempotencyKey)
	}

	client := s.httpClient
	if strings.HasPrefix(pathAndQuery, "/v1/trading/autopilot/run-now") && s.longClient != nil {
		client = s.longClient
	}
	resp, err := client.Do(req) // #nosec G704 -- configured internal trading-engine URL
	if err != nil {
		return 0, err
	}
	defer func() { _ = resp.Body.Close() }()

	raw, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if err != nil {
		return resp.StatusCode, err
	}

	if resp.StatusCode >= 400 {
		up := newUpstreamProblem(resp.StatusCode, raw)
		return resp.StatusCode, up
	}

	if out != nil && len(raw) > 0 {
		if err := json.Unmarshal(raw, out); err != nil {
			return resp.StatusCode, fmt.Errorf("decode trading-engine response: %w", err)
		}
	}
	return resp.StatusCode, nil
}

// ForwardRaw sends a request to trading-engine and returns raw bytes plus Content-Type and Content-Disposition.
func (s *Service) ForwardRaw(
	ctx context.Context,
	method string,
	pathAndQuery string,
) (int, string, string, []byte, error) {
	target := s.baseURL.String() + pathAndQuery
	req, err := http.NewRequestWithContext(ctx, method, target, nil)
	if err != nil {
		return 0, "", "", nil, err
	}

	client := s.longClient
	if client == nil {
		client = s.httpClient
	}
	resp, err := client.Do(req) // #nosec G704 -- configured internal trading-engine URL
	if err != nil {
		return 0, "", "", nil, err
	}
	defer func() { _ = resp.Body.Close() }()

	raw, err := io.ReadAll(io.LimitReader(resp.Body, 16<<20))
	if err != nil {
		return resp.StatusCode, "", "", nil, err
	}
	if resp.StatusCode >= 400 {
		up := newUpstreamProblem(resp.StatusCode, raw)
		return resp.StatusCode, "", "", nil, up
	}

	return resp.StatusCode, resp.Header.Get("Content-Type"), resp.Header.Get("Content-Disposition"), raw, nil
}

// IssueTicket mints a 30-second single-use ticket bound to sessionID for GET /v1/trading/ws.
func (s *Service) IssueTicket(sessionID string) (string, time.Time, error) {
	var b [24]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", time.Time{}, err
	}
	tok := base64.RawURLEncoding.EncodeToString(b[:])
	now := s.now()
	exp := now.Add(ticketTTL)

	s.mu.Lock()
	defer s.mu.Unlock()
	for k, v := range s.tickets {
		if !v.expiresAt.After(now) {
			delete(s.tickets, k)
		}
	}
	for len(s.tickets) >= maxActiveTickets {
		var oldestKey string
		var oldestExp time.Time
		for k, v := range s.tickets {
			if oldestKey == "" || v.expiresAt.Before(oldestExp) {
				oldestKey = k
				oldestExp = v.expiresAt
			}
		}
		if oldestKey == "" {
			break
		}
		delete(s.tickets, oldestKey)
	}
	s.tickets[tok] = wsTicket{sessionID: sessionID, expiresAt: exp}
	return tok, exp, nil
}

// RedeemTicket atomically consumes a one-time WebSocket ticket and returns its auth session ID.
func (s *Service) RedeemTicket(tok string) (string, bool) {
	tok = strings.TrimSpace(tok)
	if tok == "" {
		return "", false
	}
	now := s.now()
	s.mu.Lock()
	defer s.mu.Unlock()
	entry, ok := s.tickets[tok]
	if !ok {
		return "", false
	}
	delete(s.tickets, tok)
	if !entry.expiresAt.After(now) {
		return "", false
	}
	return entry.sessionID, true
}

// ChatStreamHandler proxies POST /v1/trading/chat/stream with unbuffered SSE flushing.
func (s *Service) ChatStreamHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.Header().Set("Allow", http.MethodPost)
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		rc := http.NewResponseController(w)
		_ = rc.SetWriteDeadline(time.Time{})

		body, err := io.ReadAll(io.LimitReader(r.Body, 2<<20))
		if err != nil {
			http.Error(w, "bad request", http.StatusBadRequest)
			return
		}
		req, err := http.NewRequestWithContext(
			r.Context(),
			http.MethodPost,
			s.baseURL.String()+"/v1/trading/chat/stream",
			bytes.NewReader(body),
		)
		if err != nil {
			http.Error(w, "internal error", http.StatusInternalServerError)
			return
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Accept", "text/event-stream")
		if idem := r.Header.Get("Idempotency-Key"); idem != "" {
			req.Header.Set("Idempotency-Key", idem)
		}

		resp, err := s.sseClient.Do(req) // #nosec G704 -- configured internal trading-engine URL
		if err != nil {
			http.Error(w, "trading engine unavailable", http.StatusBadGateway)
			return
		}
		defer func() { _ = resp.Body.Close() }()

		if ct := resp.Header.Get("Content-Type"); ct != "" {
			w.Header().Set("Content-Type", ct)
		} else {
			w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
		}
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-Accel-Buffering", "no")
		w.WriteHeader(resp.StatusCode)
		_ = rc.Flush()

		buf := make([]byte, 4096)
		for {
			n, readErr := resp.Body.Read(buf)
			if n > 0 {
				if _, werr := w.Write(buf[:n]); werr != nil {
					return
				}
				_ = rc.Flush()
			}
			if readErr != nil {
				if !errors.Is(readErr, io.EOF) {
					return
				}
				return
			}
		}
	})
}

// WSHandler upgrades GET /v1/trading/ws?ticket=... and relays frames to trading-engine.
type WSHandler struct {
	Svc          *Service
	SessionValid func(ctx context.Context, authSession string) bool
	OriginHosts  []string
	// Recheck is how often an open connection checks its session again (0 = every 15 seconds).
	Recheck time.Duration
}

// watchSession ends the connection once its session is revoked, expired or its user is disabled.
func (h *WSHandler) watchSession(ctx context.Context, stop context.CancelFunc, session string) {
	every := h.Recheck
	if every <= 0 {
		every = 15 * time.Second
	}
	t := time.NewTicker(every)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			if !h.SessionValid(ctx, session) {
				stop()
				return
			}
		}
	}
}

func (h *WSHandler) upstreamWSURL() string {
	u := *h.Svc.baseURL
	if u.Scheme == "https" {
		u.Scheme = "wss"
	} else {
		u.Scheme = "ws"
	}
	u.Path = "/v1/trading/ws"
	u.RawQuery = ""
	return u.String()
}

// ServeHTTP validates one-time ticket, Origin, and relays WebSocket messages to trading-engine.
func (h *WSHandler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if h.Svc == nil {
		http.Error(w, "trading engine not configured", http.StatusServiceUnavailable)
		return
	}
	authSession, ok := h.Svc.RedeemTicket(r.URL.Query().Get("ticket"))
	if !ok || (h.SessionValid != nil && !h.SessionValid(r.Context(), authSession)) {
		http.Error(w, "unauthorized", http.StatusUnauthorized)
		return
	}

	select {
	case h.Svc.wsSem <- struct{}{}:
		defer func() { <-h.Svc.wsSem }()
	default:
		http.Error(w, "too many trading websocket connections", http.StatusTooManyRequests)
		return
	}

	rc := http.NewResponseController(w)
	_ = rc.SetReadDeadline(time.Time{})
	_ = rc.SetWriteDeadline(time.Time{})

	clientWS, err := websocket.Accept(w, r, &websocket.AcceptOptions{
		OriginPatterns: h.OriginHosts,
	})
	if err != nil {
		return
	}
	clientWS.SetReadLimit(maxWSMessage)
	defer func() { _ = clientWS.CloseNow() }()

	ctx, cancel := context.WithCancel(r.Context())
	defer cancel()

	dialCtx, dialCancel := context.WithTimeout(ctx, 10*time.Second)
	upstreamWS, _, err := websocket.Dial(dialCtx, h.upstreamWSURL(), &websocket.DialOptions{
		HTTPClient: h.Svc.sseClient,
	})
	dialCancel()
	if err != nil {
		_ = clientWS.Close(websocket.StatusTryAgainLater, "trading engine unavailable")
		return
	}
	upstreamWS.SetReadLimit(maxWSMessage)
	defer func() { _ = upstreamWS.CloseNow() }()

	var wg sync.WaitGroup
	wg.Add(2)

	relay := func(dst, src *websocket.Conn) {
		defer wg.Done()
		defer cancel()
		for {
			typ, data, readErr := src.Read(ctx)
			if readErr != nil {
				return
			}
			wctx, wcancel := context.WithTimeout(ctx, 15*time.Second)
			writeErr := dst.Write(wctx, typ, data)
			wcancel()
			if writeErr != nil {
				return
			}
		}
	}

	if h.SessionValid != nil {
		go h.watchSession(ctx, cancel, authSession)
	}
	go relay(upstreamWS, clientWS)
	go relay(clientWS, upstreamWS)
	wg.Wait()
}
