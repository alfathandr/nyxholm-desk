package sshx

import (
	"context"
	"encoding/json"
	"net"
	"net/http"
	"sync"
	"time"

	"github.com/coder/websocket"
)

const maxMessage = 1 << 20 // blueprint §8.3

// WSHandler serves /v1/ws/ssh. Authentication is the one-time ticket; Access has already been checked.
type WSHandler struct {
	Mgr *Manager
	// SessionValid reports whether the auth session a ticket was issued to is still alive.
	SessionValid func(ctx context.Context, authSession string) bool
	// OriginHosts are the hosts allowed in the Origin header.
	OriginHosts []string
}

type hopMsg struct {
	Address           string   `json:"address"`
	Port              int      `json:"port"`
	User              string   `json:"user"`
	Password          string   `json:"password"`
	PrivateKey        string   `json:"privateKey"`
	Passphrase        string   `json:"passphrase"`
	Certificate       string   `json:"certificate"`
	Interactive       bool     `json:"interactive"`
	KnownFingerprints []string `json:"knownFingerprints"`
}

type inMsg struct {
	T            string            `json:"t"`
	HostID       string            `json:"hostId"`
	Label        string            `json:"label"`
	Cols         int               `json:"cols"`
	Rows         int               `json:"rows"`
	Term         string            `json:"term"`
	Env          map[string]string `json:"env"`
	Startup      string            `json:"startup"`
	KeepAliveSec int               `json:"keepAliveSec"`
	AgentForward bool              `json:"agentForward"`
	Record       bool              `json:"record"`
	Hops         []hopMsg          `json:"hops"`
	SessionID    string            `json:"sessionId"`
	LastSeq      uint64            `json:"lastSeq"`
	Fingerprint  string            `json:"fingerprint"`
	Answers      []string          `json:"answers"`
}

type conn struct {
	c       *websocket.Conn
	wmu     sync.Mutex
	ctx     context.Context
	answers chan inMsg
}

func (c *conn) json(v any) error {
	b, _ := json.Marshal(v)
	c.wmu.Lock()
	defer c.wmu.Unlock()
	ctx, cancel := context.WithTimeout(c.ctx, 10*time.Second)
	defer cancel()
	return c.c.Write(ctx, websocket.MessageText, b)
}

func (c *conn) data(b []byte) error {
	c.wmu.Lock()
	defer c.wmu.Unlock()
	ctx, cancel := context.WithTimeout(c.ctx, 30*time.Second)
	defer cancel()
	return c.c.Write(ctx, websocket.MessageBinary, b)
}

// ServeHTTP upgrades and runs the protocol.
func (h *WSHandler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	authSession, ok := h.Mgr.RedeemTicket(r.URL.Query().Get("ticket"))
	if !ok || (h.SessionValid != nil && !h.SessionValid(r.Context(), authSession)) {
		http.Error(w, "unauthorized", http.StatusUnauthorized)
		return
	}
	rc := http.NewResponseController(w) // the server's Read/WriteTimeout must not cut a long-lived terminal
	_ = rc.SetReadDeadline(time.Time{})
	_ = rc.SetWriteDeadline(time.Time{})
	ws, err := websocket.Accept(w, r, &websocket.AcceptOptions{OriginPatterns: h.OriginHosts})
	if err != nil {
		return // Accept already replied (bad origin or handshake)
	}
	ws.SetReadLimit(maxMessage)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	c := &conn{c: ws, ctx: ctx, answers: make(chan inMsg, 4)}
	src, _, _ := net.SplitHostPort(r.RemoteAddr)
	if f := r.Header.Get("Cf-Connecting-Ip"); f != "" {
		src = f
	}
	h.run(ctx, c, src)
	_ = ws.CloseNow()
}

func (h *WSHandler) run(ctx context.Context, c *conn, src string) {
	var (
		mu    sync.Mutex
		cur   *Session
		att   *Attachment
		start sync.Once
	)
	connCtx, abort := context.WithCancel(ctx)
	get := func() *Session { mu.Lock(); defer mu.Unlock(); return cur }
	set := func(s *Session, a *Attachment) { mu.Lock(); cur, att = s, a; mu.Unlock() }
	defer func() {
		abort()
		mu.Lock()
		s, a := cur, att
		mu.Unlock()
		if s != nil && a != nil {
			s.Detach(a)
		}
	}()
	bind := func(s *Session, lastSeq uint64) {
		a, err := s.Attach(lastSeq)
		if err != nil {
			_ = c.json(map[string]any{"t": "error", "code": "session_ended"})
			return
		}
		set(s, a)
		_ = c.json(map[string]any{"t": "connected", "sessionId": s.ID, "seq": s.Seq(), "truncated": a.Truncated, "hostId": s.HostID})
		go h.forward(ctx, c, s, a)
	}
	for {
		typ, data, err := c.c.Read(ctx)
		if err != nil {
			return
		}
		if typ == websocket.MessageBinary {
			if s := get(); s != nil {
				if s.Write(data) != nil {
					return
				}
			}
			continue
		}
		var m inMsg
		if json.Unmarshal(data, &m) != nil {
			_ = c.json(map[string]any{"t": "error", "code": "bad_message"})
			return
		}
		switch m.T {
		case "ping":
			_ = c.json(map[string]any{"t": "pong"})
		case "resize":
			if s := get(); s != nil {
				_ = s.Resize(m.Cols, m.Rows)
			}
		case "close":
			if s := get(); s != nil {
				s.Close()
			}
			return
		case "hostkey.accept", "kbd-interactive.answer":
			select {
			case c.answers <- m:
			default:
			}
		case "resume":
			if get() != nil {
				continue
			}
			s, ok := h.Mgr.Get(m.SessionID)
			if !ok {
				_ = c.json(map[string]any{"t": "error", "code": "session_ended"})
				continue
			}
			bind(s, m.LastSeq)
		case "connect":
			if get() != nil {
				continue
			}
			started := false
			start.Do(func() { started = true })
			if !started {
				continue
			}
			cctx, cancel := context.WithTimeout(connCtx, 2*time.Minute)
			go func() {
				defer cancel()
				s, err := h.connect(cctx, c, m, src)
				if err != nil {
					_ = c.json(map[string]any{"t": "error", "code": Code(err)})
					_ = c.c.Close(websocket.StatusNormalClosure, "")
					return
				}
				// Binding from the goroutine is safe: input frames arrive only after "connected".
				a, aerr := s.Attach(0)
				if aerr != nil {
					return
				}
				set(s, a)
				_ = c.json(map[string]any{"t": "connected", "sessionId": s.ID, "seq": s.Seq(), "hostId": s.HostID})
				go h.forward(ctx, c, s, a)
			}()
		}
	}
}

func (h *WSHandler) connect(ctx context.Context, c *conn, m inMsg, src string) (*Session, error) {
	if len(m.Hops) == 0 {
		return nil, ErrBadTarget
	}
	hops := make([]Hop, len(m.Hops))
	for i, x := range m.Hops {
		hops[i] = Hop{Address: x.Address, Port: x.Port, User: x.User, KnownFingerprints: x.KnownFingerprints,
			Auth: Auth{Password: x.Password, PrivateKey: x.PrivateKey, Passphrase: x.Passphrase, Certificate: x.Certificate, Interactive: x.Interactive}}
	}
	ka := time.Duration(clamp(m.KeepAliveSec, 30, 5, 600)) * time.Second
	return h.Mgr.Connect(ctx, hops, SessionParams{
		HostID: m.HostID, Label: m.Label, Cols: m.Cols, Rows: m.Rows, Term: m.Term, Env: m.Env, Startup: m.Startup,
		KeepAlive: ka, AgentForward: m.AgentForward, Record: m.Record, Source: src,
	}, &wsPrompter{c: c})
}

// forward pumps session output to the browser until the attachment ends.
func (h *WSHandler) forward(ctx context.Context, c *conn, s *Session, a *Attachment) {
	for {
		select {
		case b := <-a.C:
			if c.data(b) != nil {
				s.Detach(a)
				return
			}
		case <-s.Done():
			// Drain what is already queued, then report the exit.
			for {
				select {
				case b := <-a.C:
					_ = c.data(b)
				default:
					e := s.Exit()
					if e == nil {
						e = &ExitInfo{}
					}
					_ = c.json(map[string]any{"t": "exit", "code": e.Code, "signal": e.Signal, "reason": e.Reason})
					_ = c.c.Close(websocket.StatusNormalClosure, "")
					return
				}
			}
		case <-a.Done():
			_ = c.json(map[string]any{"t": "status", "state": "replaced"})
			return
		case <-ctx.Done():
			return
		}
	}
}

type wsPrompter struct{ c *conn }

func (p *wsPrompter) HostKey(ctx context.Context, hop int, fp, keyType string) (bool, error) {
	if err := p.c.json(map[string]any{"t": "hostkey.verify", "hop": hop, "fingerprint": fp, "keyType": keyType, "known": false}); err != nil {
		return false, err
	}
	tctx, cancel := context.WithTimeout(ctx, 60*time.Second)
	defer cancel()
	for {
		select {
		case m := <-p.c.answers:
			if m.T == "hostkey.accept" {
				return m.Fingerprint == fp, nil // the user must accept exactly the fingerprint that was shown
			}
		case <-tctx.Done():
			return false, tctx.Err()
		}
	}
}

func (p *wsPrompter) Interactive(ctx context.Context, name, instr string, qs []string, echos []bool) ([]string, error) {
	if err := p.c.json(map[string]any{"t": "kbd-interactive.prompt", "name": name, "instruction": instr, "prompts": qs, "echos": echos}); err != nil {
		return nil, err
	}
	tctx, cancel := context.WithTimeout(ctx, 2*time.Minute)
	defer cancel()
	for {
		select {
		case m := <-p.c.answers:
			if m.T == "kbd-interactive.answer" {
				if len(m.Answers) != len(qs) {
					return nil, ErrAuthFailed
				}
				return m.Answers, nil
			}
		case <-tctx.Done():
			return nil, tctx.Err()
		}
	}
}

func (p *wsPrompter) Changed(hop int, fp, keyType string) {
	_ = p.c.json(map[string]any{"t": "hostkey.verify", "hop": hop, "fingerprint": fp, "keyType": keyType, "known": "changed"})
}
