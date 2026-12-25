package aix

import (
	"context"
	"database/sql"
	"errors"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
)

// Errors.
var (
	ErrNotFound    = errors.New("aix: provider not found")
	ErrNoProviders = errors.New("aix: no providers configured")
	ErrInvalid     = errors.New("aix: invalid provider")
	// ErrAllFailed wraps the per-provider failures when every provider in the chain failed.
	ErrAllFailed = errors.New("aix: all providers failed")
)

const (
	maxProviders = 12
	firstToken   = 30 * time.Second
)

// Service stores providers (keys sealed with the server KEK) and runs requests with fallback.
type Service struct {
	DB *sql.DB
	// Public reaches vendor APIs and any public host; Private additionally reaches private addresses (owner-approved providers).
	Public, Private *http.Client
	Env             *crypto.Envelope
	Now             func() time.Time
	// FirstToken overrides the 30 s wait for the first token (tests).
	FirstToken time.Duration
	mu         sync.Mutex
}

// New returns a Service.
func New(db *sql.DB, env *crypto.Envelope, public, private *http.Client) *Service {
	return &Service{DB: db, Env: env, Public: public, Private: private, Now: time.Now, FirstToken: firstToken}
}

func aad(id string) []byte { return []byte("ai:" + id) }

// Spec is a provider as submitted by the user.
type Spec struct {
	ID           string
	Label        string
	Kind         string
	BaseURL      string
	Model        string
	Key          string // empty on update = keep the stored key
	AllowPrivate bool
}

func validate(sp *Spec, creating bool) error {
	sp.Label, sp.Model, sp.BaseURL = strings.TrimSpace(sp.Label), strings.TrimSpace(sp.Model), strings.TrimSpace(sp.BaseURL)
	if sp.Label == "" || len(sp.Label) > 80 || sp.Model == "" || len(sp.Model) > 120 {
		return ErrInvalid
	}
	switch sp.Kind {
	case KindGemini, KindAnthropic:
	case KindOpenAI:
		if sp.BaseURL == "" {
			return ErrInvalid
		}
	default:
		return ErrInvalid
	}
	if sp.BaseURL != "" {
		u, err := url.Parse(sp.BaseURL)
		if err != nil || (u.Scheme != "https" && u.Scheme != "http") || u.Host == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" {
			return ErrInvalid
		}
		if u.Scheme == "http" && !sp.AllowPrivate {
			return ErrInvalid // plain http only for owner-approved private providers
		}
	}
	if creating && (len(sp.Key) < 4 || len(sp.Key) > 400) {
		return ErrInvalid
	}
	if !creating && sp.Key != "" && (len(sp.Key) < 4 || len(sp.Key) > 400) {
		return ErrInvalid
	}
	return nil
}

// Save creates or updates a provider and returns its id.
func (s *Service) Save(ctx context.Context, sp Spec) (string, error) {
	creating := sp.ID == ""
	if err := validate(&sp, creating); err != nil {
		return "", err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if creating {
		var n int
		if err := s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM ai_providers`).Scan(&n); err != nil {
			return "", err
		}
		if n >= maxProviders {
			return "", ErrInvalid
		}
		sp.ID = uuid.NewString()
		enc, err := s.Env.Seal([]byte(sp.Key), aad(sp.ID))
		if err != nil {
			return "", err
		}
		_, err = s.DB.ExecContext(ctx, `INSERT INTO ai_providers(id,label,kind,base_url,model,enc_key,allow_private,position,created_at) VALUES(?,?,?,?,?,?,?,?,?)`,
			sp.ID, sp.Label, sp.Kind, sp.BaseURL, sp.Model, enc, b2i(sp.AllowPrivate), n, s.Now().Unix())
		return sp.ID, err
	}
	res, err := s.DB.ExecContext(ctx, `UPDATE ai_providers SET label=?, kind=?, base_url=?, model=?, allow_private=? WHERE id=?`, sp.Label, sp.Kind, sp.BaseURL, sp.Model, b2i(sp.AllowPrivate), sp.ID)
	if err != nil {
		return "", err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return "", ErrNotFound
	}
	if sp.Key != "" {
		enc, err := s.Env.Seal([]byte(sp.Key), aad(sp.ID))
		if err != nil {
			return "", err
		}
		if _, err := s.DB.ExecContext(ctx, `UPDATE ai_providers SET enc_key=? WHERE id=?`, enc, sp.ID); err != nil {
			return "", err
		}
	}
	return sp.ID, nil
}

func b2i(b bool) int {
	if b {
		return 1
	}
	return 0
}

// Delete removes a provider and closes the gap in the order.
func (s *Service) Delete(ctx context.Context, id string) error {
	res, err := s.DB.ExecContext(ctx, `DELETE FROM ai_providers WHERE id=?`, id)
	if err != nil {
		return err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return ErrNotFound
	}
	return nil
}

// Reorder sets the fallback order; ids must be exactly the configured providers.
func (s *Service) Reorder(ctx context.Context, ids []string) error {
	cur, err := s.List(ctx)
	if err != nil {
		return err
	}
	if len(cur) != len(ids) {
		return ErrInvalid
	}
	have := map[string]bool{}
	for _, p := range cur {
		have[p.ID] = true
	}
	seen := map[string]bool{}
	for _, id := range ids {
		if !have[id] || seen[id] {
			return ErrInvalid
		}
		seen[id] = true
	}
	tx, err := s.DB.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	for i, id := range ids {
		if _, err := tx.ExecContext(ctx, `UPDATE ai_providers SET position=? WHERE id=?`, i, id); err != nil {
			return err
		}
	}
	return tx.Commit()
}

// List returns providers in fallback order, without keys.
func (s *Service) List(ctx context.Context) ([]Provider, error) {
	return s.load(ctx, "", false)
}

func (s *Service) load(ctx context.Context, id string, withKey bool) ([]Provider, error) {
	q := `SELECT id,label,kind,base_url,model,allow_private,enc_key FROM ai_providers`
	var args []any
	if id != "" {
		q += ` WHERE id=?`
		args = append(args, id)
	}
	q += ` ORDER BY position, created_at`
	rows, err := s.DB.QueryContext(ctx, q, args...)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []Provider{}
	for rows.Next() {
		var p Provider
		var ap int
		var enc []byte
		if err := rows.Scan(&p.ID, &p.Label, &p.Kind, &p.BaseURL, &p.Model, &ap, &enc); err != nil {
			return nil, err
		}
		p.AllowPrivate = ap == 1
		if withKey {
			k, err := s.Env.Open(enc, aad(p.ID))
			if err != nil {
				return nil, err
			}
			p.Key = string(k)
		}
		out = append(out, p)
	}
	return out, rows.Err()
}

func (s *Service) client(p Provider) *http.Client {
	if p.AllowPrivate && s.Private != nil {
		return s.Private
	}
	return s.Public
}

// TestResult is the outcome of a connection test (AI-02).
type TestResult struct {
	OK        bool   `json:"ok"`
	LatencyMs int    `json:"latencyMs"`
	Model     string `json:"model"`
	Answer    string `json:"answer,omitempty"`
	Error     string `json:"error,omitempty"`
}

type collect struct{ b strings.Builder }

func (c *collect) Delta(t string) { c.b.WriteString(t) }

// Test sends a tiny prompt to one provider and reports success, latency, model and the real error text.
func (s *Service) Test(ctx context.Context, id string) (TestResult, error) {
	ps, err := s.load(ctx, id, true)
	if err != nil {
		return TestResult{}, err
	}
	if len(ps) == 0 {
		return TestResult{}, ErrNotFound
	}
	p := ps[0]
	cctx, cancel := context.WithTimeout(ctx, 25*time.Second)
	defer cancel()
	var c collect
	start := s.Now()
	_, err = p.Stream(cctx, s.client(p), Request{Feature: "test", Messages: []Message{{Role: "user", Content: "Reply with the single word: pong"}}, MaxTokens: 16}, &c)
	r := TestResult{Model: p.Model, LatencyMs: int(s.Now().Sub(start).Milliseconds())}
	if err != nil {
		var ae *Error
		if errors.As(err, &ae) {
			r.Error = ae.Message
		} else {
			r.Error = "failed"
		}
		s.logUsage(ctx, "test", p, 0, 0, false, r.LatencyMs)
		return r, nil
	}
	r.OK, r.Answer = true, strings.TrimSpace(c.b.String())
	if len(r.Answer) > 80 {
		r.Answer = r.Answer[:80]
	}
	s.logUsage(ctx, "test", p, 0, 0, true, r.LatencyMs)
	return r, nil
}

// Attempt is one provider tried during a request.
type Attempt struct {
	Provider Provider
	Err      string
}

// Complete tries providers in order until one starts answering (AI-03). `onProvider` is told which provider answers before the
// first delta; secrets are redacted from the prompt first (AI-05). Mid-stream failures are not retried elsewhere.
func (s *Service) Complete(ctx context.Context, r Request, sink Sink, onProvider func(Provider, []Attempt)) (Provider, Result, []Attempt, error) {
	ps, err := s.load(ctx, "", true)
	if err != nil {
		return Provider{}, Result{}, nil, err
	}
	if len(ps) == 0 {
		return Provider{}, Result{}, nil, ErrNoProviders
	}
	r.System = Redact(r.System)
	msgs := make([]Message, len(r.Messages))
	for i, m := range r.Messages {
		msgs[i] = Message{Role: m.Role, Content: Redact(m.Content), Images: m.Images}
	}
	r.Messages = msgs
	if r.ProviderID != "" {
		for i, p := range ps {
			if p.ID == r.ProviderID && i > 0 {
				reordered := make([]Provider, 0, len(ps))
				reordered = append(reordered, p)
				reordered = append(reordered, ps[:i]...)
				reordered = append(reordered, ps[i+1:]...)
				ps = reordered
				break
			}
		}
	}
	var attempts []Attempt
	for _, p := range ps {
		actx, cancel := context.WithCancel(ctx)
		started := false
		timer := time.AfterFunc(s.FirstToken, cancel)
		wrapped := sinkFunc(func(t string) {
			if !started {
				started = true
				timer.Stop()
				onProvider(p, attempts)
			}
			sink.Delta(t)
		})
		res, err := p.Stream(actx, s.client(p), r, wrapped)
		timer.Stop()
		cancel()
		if err == nil {
			s.logUsage(ctx, r.Feature, p, res.TokensIn, res.TokensOut, true, int(res.Latency.Milliseconds()))
			return p, res, attempts, nil
		}
		s.logUsage(ctx, r.Feature, p, 0, 0, false, 0)
		var ae *Error
		msg := "failed"
		if errors.As(err, &ae) {
			msg = ae.Message
		}
		attempts = append(attempts, Attempt{Provider: p, Err: msg})
		if started || ctx.Err() != nil || (ae != nil && !ae.Fallback) {
			return p, Result{}, attempts, err // already streaming (or the caller left): do not switch providers mid-answer
		}
	}
	return Provider{}, Result{}, attempts, ErrAllFailed
}

type sinkFunc func(string)

func (f sinkFunc) Delta(t string) { f(t) }

func (s *Service) logUsage(ctx context.Context, feature string, p Provider, in, out int, ok bool, ms int) {
	if feature == "" {
		feature = "chat"
	}
	_, _ = s.DB.ExecContext(context.WithoutCancel(ctx), `INSERT INTO ai_usage(at,feature,provider_id,label,model,tokens_in,tokens_out,ok,latency_ms) VALUES(?,?,?,?,?,?,?,?,?)`,
		s.Now().Unix(), feature, p.ID, p.Label, p.Model, in, out, b2i(ok), ms)
}

// UsageRow is one log line.
type UsageRow struct {
	At        int64  `json:"at"`
	Feature   string `json:"feature"`
	Label     string `json:"label"`
	Model     string `json:"model"`
	TokensIn  int    `json:"tokensIn"`
	TokensOut int    `json:"tokensOut"`
	OK        bool   `json:"ok"`
	LatencyMs int    `json:"latencyMs"`
}

// Usage returns the latest log lines (AI-06). Old rows beyond 90 days are pruned on read.
func (s *Service) Usage(ctx context.Context, limit int) ([]UsageRow, error) {
	if limit <= 0 || limit > 200 {
		limit = 50
	}
	_, _ = s.DB.ExecContext(ctx, `DELETE FROM ai_usage WHERE at < ?`, s.Now().AddDate(0, 0, -90).Unix())
	rows, err := s.DB.QueryContext(ctx, `SELECT at,feature,label,model,tokens_in,tokens_out,ok,latency_ms FROM ai_usage ORDER BY id DESC LIMIT ?`, limit)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []UsageRow{}
	for rows.Next() {
		var u UsageRow
		var ok int
		if err := rows.Scan(&u.At, &u.Feature, &u.Label, &u.Model, &u.TokensIn, &u.TokensOut, &ok, &u.LatencyMs); err != nil {
			return nil, err
		}
		u.OK = ok == 1
		out = append(out, u)
	}
	return out, rows.Err()
}
