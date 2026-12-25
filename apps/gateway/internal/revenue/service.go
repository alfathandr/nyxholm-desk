package revenue

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"regexp"
	"strconv"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
)

// ErrNotConnected means no Midtrans key is stored.
var ErrNotConnected = errors.New("revenue: midtrans is not connected")

// ErrBadOrder rejects order ids outside Midtrans' own alphabet.
var ErrBadOrder = errors.New("revenue: bad order id")

var orderRE = regexp.MustCompile(`^[A-Za-z0-9._~-]{1,100}$`)

const (
	kvConn     = "conn"
	kvLastSync = "last_sync"
	kvLastErr  = "last_error"
	aad        = "revenue:conn"
	keepDays   = 400
)

// Service owns the key, the aggregate cache and the periodic re-check.
type Service struct {
	DB  *sql.DB
	Env *crypto.Envelope
	// HTTP must be an egress-restricted client; nil uses a plain client with a timeout.
	HTTP *http.Client
	Log  *slog.Logger
	Now  func() time.Time
	// Base URLs, overridable in tests.
	BaseProduction string
	BaseSandbox    string

	mu   sync.Mutex
	hits []time.Time // notification rate limit
}

// New returns a Service with production defaults.
func New(db *sql.DB, env *crypto.Envelope, hc *http.Client, log *slog.Logger) *Service {
	return &Service{DB: db, Env: env, HTTP: hc, Log: log, Now: time.Now, BaseProduction: BaseProduction, BaseSandbox: BaseSandbox}
}

type conn struct {
	Key     string `json:"key"`
	Sandbox bool   `json:"sandbox"`
}

func (s *Service) kvGet(ctx context.Context, k string) ([]byte, error) {
	var v []byte
	err := s.DB.QueryRowContext(ctx, `SELECT v FROM rev_kv WHERE k=?`, k).Scan(&v)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	return v, err
}

func (s *Service) kvSet(ctx context.Context, k string, v []byte) error {
	_, err := s.DB.ExecContext(ctx, `INSERT INTO rev_kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v`, k, v)
	return err
}

func (s *Service) client(ctx context.Context) (*Client, bool, error) {
	enc, err := s.kvGet(ctx, kvConn)
	if err != nil {
		return nil, false, err
	}
	if enc == nil {
		return nil, false, ErrNotConnected
	}
	plain, err := s.Env.Open(enc, []byte(aad))
	if err != nil {
		return nil, false, err
	}
	var c conn
	if err := json.Unmarshal(plain, &c); err != nil {
		return nil, false, err
	}
	return s.newClient(c), c.Sandbox, nil
}

func (s *Service) newClient(c conn) *Client {
	base := s.BaseProduction
	if c.Sandbox {
		base = s.BaseSandbox
	}
	return &Client{Base: base, Key: c.Key, HTTP: s.HTTP}
}

// Connect verifies the key can read, then stores it sealed with the server KEK (REV-02, REV-04).
func (s *Service) Connect(ctx context.Context, key string, sandbox bool) error {
	if len(key) < 8 || len(key) > 200 {
		return ErrAuth
	}
	c := conn{Key: key, Sandbox: sandbox}
	if err := s.newClient(c).Ping(ctx); err != nil {
		return err
	}
	b, _ := json.Marshal(c)
	enc, err := s.Env.Seal(b, []byte(aad))
	if err != nil {
		return err
	}
	if err := s.kvSet(ctx, kvConn, enc); err != nil {
		return err
	}
	_ = s.kvSet(ctx, kvLastErr, nil)
	return nil
}

// Disconnect removes the key. The cached aggregates stay (they can always be rebuilt) unless purge is set.
func (s *Service) Disconnect(ctx context.Context, purge bool) error {
	if _, err := s.DB.ExecContext(ctx, `DELETE FROM rev_kv WHERE k IN (?,?,?)`, kvConn, kvLastSync, kvLastErr); err != nil {
		return err
	}
	if purge {
		_, err := s.DB.ExecContext(ctx, `DELETE FROM rev_tx`)
		return err
	}
	return nil
}

// Test re-checks the stored key (REV-04).
func (s *Service) Test(ctx context.Context) error {
	c, _, err := s.client(ctx)
	if err != nil {
		return err
	}
	return c.Ping(ctx)
}

// Info is the Settings → Connections card.
type Info struct {
	Connected bool   `json:"connected"`
	Sandbox   bool   `json:"sandbox"`
	LastSync  int64  `json:"lastSync"`
	LastError string `json:"lastError"`
	Orders    int    `json:"orders"`
}

// Info reports connection state without exposing the key.
func (s *Service) Info(ctx context.Context) (Info, error) {
	var i Info
	if _, sb, err := s.client(ctx); err == nil {
		i.Connected, i.Sandbox = true, sb
	} else if !errors.Is(err, ErrNotConnected) {
		return i, err
	}
	if v, _ := s.kvGet(ctx, kvLastSync); v != nil {
		i.LastSync, _ = strconv.ParseInt(string(v), 10, 64)
	}
	if v, _ := s.kvGet(ctx, kvLastErr); v != nil {
		i.LastError = string(v)
	}
	_ = s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM rev_tx`).Scan(&i.Orders)
	return i, nil
}

func (s *Service) upsert(ctx context.Context, t *Tx) error {
	var settled int64
	if !t.SettledAt.IsZero() {
		settled = t.SettledAt.Unix()
	}
	_, err := s.DB.ExecContext(ctx, `INSERT INTO rev_tx(order_id,tx_id,amount,status,fraud,payment_type,created_at,settled_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)
ON CONFLICT(order_id) DO UPDATE SET tx_id=excluded.tx_id, amount=excluded.amount, status=excluded.status, fraud=excluded.fraud, payment_type=excluded.payment_type, created_at=excluded.created_at, settled_at=excluded.settled_at, updated_at=excluded.updated_at`,
		t.OrderID, t.TxID, t.Amount, t.Status, t.Fraud, t.PaymentType, t.CreatedAt.Unix(), settled, s.Now().Unix())
	return err
}

// Ingest fetches the authoritative state of one order and stores it.
func (s *Service) Ingest(ctx context.Context, orderID string) error {
	if !orderRE.MatchString(orderID) {
		return ErrBadOrder
	}
	c, _, err := s.client(ctx)
	if err != nil {
		return err
	}
	t, err := c.Status(ctx, orderID)
	if err != nil {
		return err
	}
	return s.upsert(ctx, t)
}

// Notify handles an HTTP notification: only the order id is used, and only to ask Midtrans for the real state, so a forged
// payload can at worst trigger a lookup. Rate-limited (30/minute) because the endpoint is public.
func (s *Service) Notify(ctx context.Context, orderID string) error {
	s.mu.Lock()
	now := s.Now()
	keep := s.hits[:0]
	for _, h := range s.hits {
		if now.Sub(h) < time.Minute {
			keep = append(keep, h)
		}
	}
	s.hits = keep
	if len(s.hits) >= 30 {
		s.mu.Unlock()
		return errors.New("revenue: rate limited")
	}
	s.hits = append(s.hits, now)
	s.mu.Unlock()
	return s.Ingest(ctx, orderID)
}

// Sync re-checks orders that may still change (pending or authorize, up to 14 days old) and prunes old rows.
func (s *Service) Sync(ctx context.Context) (int, error) {
	c, _, err := s.client(ctx)
	if err != nil {
		return 0, err
	}
	rows, err := s.DB.QueryContext(ctx, `SELECT order_id FROM rev_tx WHERE status IN ('pending','authorize') AND created_at > ? ORDER BY created_at DESC LIMIT 200`, s.Now().AddDate(0, 0, -14).Unix())
	if err != nil {
		return 0, err
	}
	var ids []string
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			_ = rows.Close()
			return 0, err
		}
		ids = append(ids, id)
	}
	if err := rows.Close(); err != nil {
		return 0, err
	}
	n := 0
	var firstErr error
	for _, id := range ids {
		t, err := c.Status(ctx, id)
		if err != nil {
			if errors.Is(err, ErrAuth) {
				_ = s.kvSet(ctx, kvLastErr, []byte("auth"))
				return n, err
			}
			if firstErr == nil && !errors.Is(err, ErrNotFound) {
				firstErr = err
			}
			continue
		}
		if err := s.upsert(ctx, t); err != nil {
			return n, err
		}
		n++
	}
	_, _ = s.DB.ExecContext(ctx, `DELETE FROM rev_tx WHERE created_at < ?`, s.Now().AddDate(0, 0, -keepDays).Unix())
	_ = s.kvSet(ctx, kvLastSync, []byte(strconv.FormatInt(s.Now().Unix(), 10)))
	if firstErr != nil {
		_ = s.kvSet(ctx, kvLastErr, []byte("upstream"))
		return n, firstErr
	}
	_ = s.kvSet(ctx, kvLastErr, nil)
	return n, nil
}

// Summary builds the Revenue payload for the last `days` days.
func (s *Service) Summary(ctx context.Context, days int) (Summary, error) {
	if days < 1 || days > 90 {
		days = 30
	}
	since := s.Now().AddDate(0, 0, -(days*2 + 35)).Unix()
	rows, err := s.DB.QueryContext(ctx, `SELECT order_id,amount,status,fraud,payment_type,created_at FROM rev_tx WHERE created_at >= ?`, since)
	if err != nil {
		return Summary{}, err
	}
	defer func() { _ = rows.Close() }()
	var all []Row
	for rows.Next() {
		var r Row
		if err := rows.Scan(&r.OrderID, &r.Amount, &r.Status, &r.Fraud, &r.PaymentType, &r.CreatedAt); err != nil {
			return Summary{}, err
		}
		all = append(all, r)
	}
	if err := rows.Err(); err != nil {
		return Summary{}, err
	}
	return Summarize(all, s.Now(), days), nil
}

// Run re-checks every 15 minutes until ctx ends (REV-03).
func (s *Service) Run(ctx context.Context) {
	t := time.NewTicker(15 * time.Minute)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			if _, err := s.Sync(ctx); err != nil && !errors.Is(err, ErrNotConnected) && s.Log != nil {
				s.Log.Debug("revenue sync failed", "err", err)
			}
		}
	}
}
