package sshx

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"errors"
	"log/slog"
	"sort"
	"sync"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/objstore"
)

// MaxSessions bounds concurrent terminals (single-user app on a 1 GB host).
const MaxSessions = 20

// ErrTooManySessions is returned when the cap is reached.
var ErrTooManySessions = errors.New("sshx: too many sessions")

// LogEntry is one connection history record (SSH-70). It never contains credentials.
type LogEntry struct {
	ID        string
	HostID    string
	Label     string
	Address   string
	User      string
	Method    string
	Source    string
	StartedAt time.Time
	EndedAt   time.Time
	Result    string // ok | failed
	Error     string // stable code, e.g. auth_failed
	Recording string // object key, if recorded
}

// Manager owns live sessions, tickets and recordings.
type Manager struct {
	Policy     DialPolicy
	Log        *slog.Logger
	OnLog      func(context.Context, LogEntry)
	Recordings objstore.Store // nil = recordings disabled
	Env        *crypto.Envelope

	mu       sync.Mutex
	sessions map[string]*Session
	tickets  map[string]ticket
	now      func() time.Time
}

type ticket struct {
	authSession string
	expires     time.Time
}

// TicketTTL is how long a WebSocket ticket is valid (blueprint §8.3).
const TicketTTL = 30 * time.Second

// NewManager creates a manager.
func NewManager(log *slog.Logger) *Manager {
	return &Manager{Log: log, sessions: map[string]*Session{}, tickets: map[string]ticket{}, now: time.Now}
}

// IssueTicket returns a one-time ticket bound to the caller's auth session.
func (m *Manager) IssueTicket(authSession string) (string, time.Time) {
	b := make([]byte, 24)
	_, _ = rand.Read(b)
	t := base64.RawURLEncoding.EncodeToString(b)
	exp := m.now().Add(TicketTTL)
	m.mu.Lock()
	defer m.mu.Unlock()
	for k, v := range m.tickets { // opportunistic cleanup
		if v.expires.Before(m.now()) {
			delete(m.tickets, k)
		}
	}
	m.tickets[t] = ticket{authSession: authSession, expires: exp}
	return t, exp
}

// RedeemTicket consumes a ticket and returns the auth session it was issued to.
func (m *Manager) RedeemTicket(t string) (string, bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	tk, ok := m.tickets[t]
	delete(m.tickets, t)
	if !ok || tk.expires.Before(m.now()) {
		return "", false
	}
	return tk.authSession, true
}

// Connect dials the chain and starts a terminal.
func (m *Manager) Connect(ctx context.Context, hops []Hop, p SessionParams, pr Prompter) (*Session, error) {
	m.mu.Lock()
	n := len(m.sessions)
	m.mu.Unlock()
	if n >= MaxSessions {
		return nil, ErrTooManySessions
	}
	started := time.Now()
	target := hops[len(hops)-1]
	entry := LogEntry{ID: uuid.NewString(), HostID: p.HostID, Label: p.Label, Address: target.Address, User: target.User, Source: p.Source, StartedAt: started}
	chain, err := Dial(ctx, hops, m.Policy, pr, time.Duration(0))
	if err != nil {
		m.logEnd(ctx, entry, err, "")
		return nil, err
	}
	entry.Method = chain.Method
	s, err := newSession(entry.ID, chain, target, p, func(s *Session) { m.ended(entry, s) })
	if err != nil {
		chain.Close()
		m.logEnd(ctx, entry, err, "")
		return nil, err
	}
	m.mu.Lock()
	m.sessions[s.ID] = s
	m.mu.Unlock()
	return s, nil
}

func (m *Manager) ended(entry LogEntry, s *Session) {
	m.mu.Lock()
	delete(m.sessions, s.ID)
	m.mu.Unlock()
	entry.Method = s.Method
	key := ""
	if s.rec != nil && m.Recordings != nil && m.Env != nil {
		key = m.saveRecording(entry, s)
	}
	m.logEnd(context.Background(), entry, nil, key)
}

func (m *Manager) saveRecording(entry LogEntry, s *Session) string {
	key := "recordings/" + entry.StartedAt.UTC().Format("2006-01") + "/" + entry.ID + ".cast.enc"
	sealed, err := m.Env.Seal(s.rec.bytes(), []byte(key))
	if err != nil {
		m.Log.Error("recording seal failed", "err", err)
		return ""
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	if err := m.Recordings.Put(ctx, key, sealed); err != nil {
		m.Log.Error("recording upload failed", "err", err)
		return ""
	}
	return key
}

func (m *Manager) logEnd(ctx context.Context, e LogEntry, err error, rec string) {
	e.EndedAt = time.Now()
	e.Recording = rec
	e.Result = "ok"
	if err != nil {
		e.Result, e.Error = "failed", Code(err)
		m.Log.Debug("ssh connect failed", "host", e.Address, "reason", err.Error())
	}
	if m.OnLog != nil {
		m.OnLog(ctx, e)
	}
}

// Code maps an error to a stable, non-sensitive client code.
func Code(err error) string {
	switch {
	case errors.Is(err, ErrHostKeyChanged):
		return "host_key_changed"
	case errors.Is(err, ErrHostKeyRejected):
		return "host_key_rejected"
	case errors.Is(err, ErrAuthFailed):
		return "auth_failed"
	case errors.Is(err, ErrBadTarget):
		return "target_not_allowed"
	case errors.Is(err, ErrTooManyHops):
		return "too_many_hops"
	case errors.Is(err, ErrTooManySessions):
		return "too_many_sessions"
	case errors.Is(err, context.DeadlineExceeded), errors.Is(err, context.Canceled):
		return "timeout"
	}
	return "connect_failed"
}

// Get returns a live session.
func (m *Manager) Get(id string) (*Session, bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	s, ok := m.sessions[id]
	return s, ok
}

// List returns live sessions, newest first.
func (m *Manager) List() []*Session {
	m.mu.Lock()
	out := make([]*Session, 0, len(m.sessions))
	for _, s := range m.sessions {
		out = append(out, s)
	}
	m.mu.Unlock()
	sort.Slice(out, func(i, j int) bool { return out[i].Started.After(out[j].Started) })
	return out
}

// Kill ends a session.
func (m *Manager) Kill(id string) bool {
	s, ok := m.Get(id)
	if ok {
		s.Close()
	}
	return ok
}

// CloseAll ends every session (shutdown).
func (m *Manager) CloseAll() {
	for _, s := range m.List() {
		s.Close()
	}
}

// PruneRecordings deletes recordings older than the retention period (SSH-72: 90 days).
func (m *Manager) PruneRecordings(ctx context.Context, keep time.Duration) (int, error) {
	if m.Recordings == nil {
		return 0, nil
	}
	objs, err := m.Recordings.List(ctx, "recordings/")
	if err != nil {
		return 0, err
	}
	n := 0
	for _, o := range objs {
		if !o.Modified.IsZero() && m.now().Sub(o.Modified) > keep {
			if err := m.Recordings.Delete(ctx, o.Key); err != nil {
				return n, err
			}
			n++
		}
	}
	return n, nil
}
