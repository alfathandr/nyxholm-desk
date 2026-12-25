package sshx

import (
	"context"
	"errors"
	"io"
	"sync"
	"time"

	"golang.org/x/crypto/ssh"
	"golang.org/x/crypto/ssh/agent"
)

const (
	// BufferBytes is the output kept per session for resume (blueprint §8.3).
	BufferBytes = 256 << 10
	// DetachTTL is how long a session survives without a browser (SSH-30).
	DetachTTL = 10 * time.Minute
)

// ExitInfo describes how a session ended.
type ExitInfo struct {
	Code   int
	Signal string
	Reason string
}

// Attachment is one browser connection to a session; data arrives on C until Done is closed.
type Attachment struct {
	C         chan []byte
	done      chan struct{}
	once      sync.Once
	Truncated bool // replay could not start at the requested sequence
}

// Done is closed when the attachment is replaced or detached.
func (a *Attachment) Done() <-chan struct{} { return a.done }

func (a *Attachment) close() { a.once.Do(func() { close(a.done) }) }

// Session is a live terminal on the target host.
type Session struct {
	ID      string
	HostID  string
	Label   string
	Address string
	User    string
	Method  string
	Started time.Time
	Source  string // client IP

	chain *Chain
	sess  *ssh.Session
	stdin io.WriteCloser

	mu       sync.Mutex
	ring     []byte
	total    uint64
	att      *Attachment
	timer    *time.Timer
	exit     *ExitInfo
	done     chan struct{}
	rec      *recording
	onEnd    func(*Session)
	closed   bool
	pumpDone chan struct{}
}

// SessionParams configures a new session.
type SessionParams struct {
	HostID, Label string
	Cols, Rows    int
	Term          string
	Env           map[string]string
	Startup       string
	KeepAlive     time.Duration
	AgentForward  bool
	AgentKey      string // PEM of the key offered to the forwarded agent
	AgentPass     string
	Record        bool
	Source        string
}

func newSession(id string, chain *Chain, hop Hop, p SessionParams, onEnd func(*Session)) (*Session, error) {
	sess, err := chain.Target().NewSession()
	if err != nil {
		return nil, err
	}
	for k, v := range p.Env { // best effort: servers commonly refuse SetEnv
		_ = sess.Setenv(k, v)
	}
	if p.AgentForward && hop.Auth.PrivateKey != "" {
		if err := forwardAgent(chain.Target(), sess, hop.Auth); err != nil {
			_ = sess.Close()
			return nil, err
		}
	}
	term := p.Term
	if term == "" {
		term = "xterm-256color"
	}
	cols, rows := clamp(p.Cols, 80, 20, 500), clamp(p.Rows, 24, 5, 200)
	if err := sess.RequestPty(term, rows, cols, ssh.TerminalModes{ssh.ECHO: 1, ssh.TTY_OP_ISPEED: 38400, ssh.TTY_OP_OSPEED: 38400}); err != nil {
		_ = sess.Close()
		return nil, err
	}
	stdin, err := sess.StdinPipe()
	if err != nil {
		_ = sess.Close()
		return nil, err
	}
	stdout, err := sess.StdoutPipe()
	if err != nil {
		_ = sess.Close()
		return nil, err
	}
	if err := sess.Shell(); err != nil {
		_ = sess.Close()
		return nil, err
	}
	s := &Session{
		ID: id, HostID: p.HostID, Label: p.Label, Address: hop.Address, User: hop.User, Method: chain.Method,
		Started: time.Now(), Source: p.Source, pumpDone: make(chan struct{}), chain: chain, sess: sess, stdin: stdin, done: make(chan struct{}), onEnd: onEnd,
	}
	if p.Record {
		s.rec = newRecording(cols, rows, term, s.Started)
	}
	go s.pump(stdout)
	go s.wait()
	if p.KeepAlive > 0 {
		go s.keepAlive(p.KeepAlive)
	}
	if p.Startup != "" {
		_, _ = stdin.Write([]byte(p.Startup + "\n"))
	}
	return s, nil
}

func clamp(v, def, lo, hi int) int {
	if v == 0 {
		return def
	}
	return min(max(v, lo), hi)
}

func (s *Session) pump(r io.Reader) {
	defer close(s.pumpDone)
	buf := make([]byte, 32<<10)
	for {
		n, err := r.Read(buf)
		if n > 0 {
			data := append([]byte(nil), buf[:n]...)
			s.mu.Lock()
			s.ring = append(s.ring, data...)
			if len(s.ring) > BufferBytes {
				s.ring = append([]byte(nil), s.ring[len(s.ring)-BufferBytes:]...)
			}
			s.total += uint64(n)
			if s.rec != nil {
				s.rec.output(time.Since(s.Started), data)
			}
			att := s.att
			s.mu.Unlock()
			if att != nil {
				select {
				case att.C <- data: // blocks when the browser is slow: backpressure on the SSH read
				case <-att.done:
				case <-s.done:
				}
			}
		}
		if err != nil {
			return
		}
	}
}

func (s *Session) wait() {
	err := s.sess.Wait()
	info := &ExitInfo{}
	var ee *ssh.ExitError
	var em *ssh.ExitMissingError
	switch {
	case err == nil:
	case errors.As(err, &ee):
		info.Code, info.Signal = ee.ExitStatus(), ee.Signal()
	case errors.As(err, &em):
		info.Reason = "connection closed"
	default:
		info.Reason = "connection lost"
	}
	select { // let the last output reach the browser before the exit notice
	case <-s.pumpDone:
	case <-time.After(2 * time.Second):
	}
	s.finish(info)
}

func (s *Session) keepAlive(every time.Duration) {
	t := time.NewTicker(every)
	defer t.Stop()
	for {
		select {
		case <-s.done:
			return
		case <-t.C:
			if _, _, err := s.chain.Target().SendRequest("keepalive@openssh.com", true, nil); err != nil {
				s.finish(&ExitInfo{Reason: "keep-alive failed"})
				return
			}
		}
	}
}

func (s *Session) finish(info *ExitInfo) {
	s.mu.Lock()
	if s.closed {
		s.mu.Unlock()
		return
	}
	s.closed = true
	s.exit = info
	if s.timer != nil {
		s.timer.Stop()
	}
	// The attachment is left open on purpose: its forwarder drains it and reports the exit on s.done.
	s.att = nil
	close(s.done)
	s.mu.Unlock()
	_ = s.sess.Close()
	s.chain.Close()
	if s.onEnd != nil {
		s.onEnd(s)
	}
}

// Done is closed when the session has ended.
func (s *Session) Done() <-chan struct{} { return s.done }

// Exit returns how the session ended (nil while running).
func (s *Session) Exit() *ExitInfo {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.exit
}

// Seq returns the number of output bytes produced so far.
func (s *Session) Seq() uint64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.total
}

// Attach binds a browser to the session, replaying buffered output after lastSeq. A previous attachment is replaced.
func (s *Session) Attach(lastSeq uint64) (*Attachment, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed {
		return nil, context.Canceled
	}
	if s.att != nil {
		s.att.close()
	}
	if s.timer != nil {
		s.timer.Stop()
		s.timer = nil
	}
	a := &Attachment{C: make(chan []byte, 64), done: make(chan struct{})}
	start := s.total - uint64(len(s.ring))
	from := lastSeq
	if lastSeq < start {
		a.Truncated = lastSeq != 0 || s.total > uint64(len(s.ring))
		from = start
	}
	if lastSeq > s.total {
		from = s.total
	}
	if off := from - start; off < uint64(len(s.ring)) {
		a.C <- append([]byte(nil), s.ring[off:]...)
	}
	s.att = a
	return a, nil
}

// Detach unbinds a if it is still current and starts the survival timer.
func (s *Session) Detach(a *Attachment) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.att != a || s.closed {
		a.close()
		return
	}
	a.close()
	s.att = nil
	s.timer = time.AfterFunc(DetachTTL, func() { s.finish(&ExitInfo{Reason: "detached too long"}) })
}

// Write sends keyboard input to the host.
func (s *Session) Write(p []byte) error {
	_, err := s.stdin.Write(p)
	return err
}

// Resize changes the pty size.
func (s *Session) Resize(cols, rows int) error {
	return s.sess.WindowChange(clamp(rows, 24, 5, 200), clamp(cols, 80, 20, 500))
}

// Close ends the session on request.
func (s *Session) Close() { s.finish(&ExitInfo{Reason: "closed"}) }

// Attached reports whether a browser is bound.
func (s *Session) Attached() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.att != nil
}

// forwardAgent exposes the hop's own key (from the Nyxholm keychain) as an in-memory agent on the remote side (SSH-22).
func forwardAgent(c *ssh.Client, sess *ssh.Session, a Auth) error {
	var raw any
	var err error
	if a.Passphrase != "" {
		raw, err = ssh.ParseRawPrivateKeyWithPassphrase([]byte(a.PrivateKey), []byte(a.Passphrase))
	} else {
		raw, err = ssh.ParseRawPrivateKey([]byte(a.PrivateKey))
	}
	if err != nil {
		return ErrAuthFailed
	}
	kr := agent.NewKeyring()
	if err := kr.Add(agent.AddedKey{PrivateKey: raw}); err != nil {
		return err
	}
	if err := agent.ForwardToAgent(c, kr); err != nil {
		return err
	}
	return agent.RequestAgentForwarding(sess)
}
