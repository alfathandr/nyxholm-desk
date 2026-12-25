// Package wax talks to the owner's OpenWA instance (WhatsApp, blueprint §6.8). The API key and webhook secret are sealed with the
// server KEK and never leave the gateway; the browser only reaches an allowlisted subset of OpenWA through the gateway.
package wax

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/events"
)

// Errors.
var (
	ErrNotConnected = errors.New("wax: whatsapp is not connected")
	ErrBadConfig    = errors.New("wax: invalid connection settings")
	ErrRejected     = errors.New("wax: openwa rejected the API key")
	ErrUpstream     = errors.New("wax: openwa unavailable")
	ErrNotAllowed   = errors.New("wax: call is not allowed")
	ErrRate         = errors.New("wax: send rate limit reached")
	ErrSignature    = errors.New("wax: bad webhook signature")
)

const (
	maxBody   = 32 << 20 // media is sent as base64 inside JSON
	maxRead   = 32 << 20
	sendLimit = 30 // messages per minute (WA-46)
)

// WebhookEvents are the OpenWA events Nyxholm subscribes to.
var WebhookEvents = []string{"message.received", "message.sent", "message.ack", "message.edited", "message.revoked", "message.failed", "message.reaction", "session.status", "session.qr", "session.disconnected", "session.reconnect_loop", "call.received"}

// Service stores the connection and forwards calls.
type Service struct {
	DB     *sql.DB
	Env    *crypto.Envelope
	Public *http.Client // public https instances
	Priv   *http.Client // self-hosted instances on private addresses (explicit, step-up protected flag)
	Hub    *events.Hub
	Now    func() time.Time

	mu    sync.Mutex
	sends []time.Time
	stat  map[string]string // last known status per session (from webhooks)
}

// New returns a Service.
func New(db *sql.DB, env *crypto.Envelope, pub, priv *http.Client, hub *events.Hub) *Service {
	return &Service{DB: db, Env: env, Public: pub, Priv: priv, Hub: hub, Now: time.Now, stat: map[string]string{}}
}

func aad(what string) []byte { return []byte("wa:" + what) }

// Info is the connection as shown to the browser (never including secrets).
type Info struct {
	Connected    bool              `json:"connected"`
	URL          string            `json:"url,omitempty"`
	AllowPrivate bool              `json:"allowPrivate,omitempty"`
	Webhooks     map[string]string `json:"webhooks"`
	Status       map[string]string `json:"status"`
}

type conn struct {
	url     string
	key     string
	secret  []byte
	private bool
}

func normalizeURL(raw string, allowPrivate bool) (string, error) {
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil || u.Host == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" || len(raw) > 300 {
		return "", ErrBadConfig
	}
	if u.Scheme != "https" && !(u.Scheme == "http" && allowPrivate) {
		return "", ErrBadConfig
	}
	u.Path = strings.TrimRight(u.Path, "/")
	return u.String(), nil
}

func (s *Service) client(private bool) *http.Client {
	if private {
		return s.Priv
	}
	return s.Public
}

func (s *Service) load(ctx context.Context) (*conn, error) {
	var u string
	var ek, es []byte
	var priv int
	err := s.DB.QueryRowContext(ctx, `SELECT url,enc_key,enc_secret,allow_private FROM wa_connection WHERE id='main'`).Scan(&u, &ek, &es, &priv)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, ErrNotConnected
	}
	if err != nil {
		return nil, err
	}
	k, err := s.Env.Open(ek, aad("key"))
	if err != nil {
		return nil, err
	}
	sec, err := s.Env.Open(es, aad("secret"))
	if err != nil {
		return nil, err
	}
	return &conn{url: u, key: string(k), secret: sec, private: priv == 1}, nil
}

func (s *Service) do(ctx context.Context, c *conn, method, path, rawQuery string, body []byte, ctype string) (int, []byte, string, error) {
	u := c.url + path
	if rawQuery != "" {
		u += "?" + rawQuery
	}
	var rd io.Reader
	if len(body) > 0 {
		rd = bytes.NewReader(body)
	}
	req, err := http.NewRequestWithContext(ctx, method, u, rd)
	if err != nil {
		return 0, nil, "", err
	}
	req.Header.Set("X-API-Key", c.key)
	req.Header.Set("Accept", "application/json, */*")
	if ctype != "" {
		req.Header.Set("Content-Type", ctype)
	}
	resp, err := s.client(c.private).Do(req) // #nosec G704 -- host is the owner's registered OpenWA URL; egress policy blocks private ranges unless explicitly allowed
	if err != nil {
		return 0, nil, "", fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	defer func() { _ = resp.Body.Close() }()
	b, err := io.ReadAll(io.LimitReader(resp.Body, maxRead))
	if err != nil {
		return 0, nil, "", ErrUpstream
	}
	return resp.StatusCode, b, resp.Header.Get("Content-Type"), nil
}

// Test checks an URL and key without storing anything (WA-01 step 1).
func (s *Service) Test(ctx context.Context, rawURL, key string, allowPrivate bool) (version string, err error) {
	u, err := normalizeURL(rawURL, allowPrivate)
	if err != nil || len(key) < 4 || len(key) > 300 {
		return "", ErrBadConfig
	}
	c := &conn{url: u, key: key, private: allowPrivate}
	code, b, _, err := s.do(ctx, c, http.MethodGet, "/api/health", "", nil, "")
	if err != nil {
		return "", err
	}
	if code != 200 {
		return "", ErrUpstream
	}
	var h struct {
		Version string `json:"version"`
	}
	_ = json.Unmarshal(b, &h)
	code, _, _, err = s.do(ctx, c, http.MethodPost, "/api/auth/validate", "", []byte(`{}`), "application/json")
	if err != nil {
		return "", err
	}
	if code == http.StatusUnauthorized || code == http.StatusForbidden {
		return "", ErrRejected
	}
	if code >= 300 {
		return "", ErrUpstream
	}
	return h.Version, nil
}

// Connect verifies and stores the connection with a fresh webhook secret. Existing webhooks of a previous connection are forgotten.
func (s *Service) Connect(ctx context.Context, rawURL, key string, allowPrivate bool) (Info, error) {
	if _, err := s.Test(ctx, rawURL, key, allowPrivate); err != nil {
		return Info{}, err
	}
	u, _ := normalizeURL(rawURL, allowPrivate)
	sec := make([]byte, 32)
	if _, err := rand.Read(sec); err != nil {
		return Info{}, err
	}
	ek, err := s.Env.Seal([]byte(key), aad("key"))
	if err != nil {
		return Info{}, err
	}
	es, err := s.Env.Seal([]byte(hex.EncodeToString(sec)), aad("secret"))
	if err != nil {
		return Info{}, err
	}
	p := 0
	if allowPrivate {
		p = 1
	}
	tx, err := s.DB.BeginTx(ctx, nil)
	if err != nil {
		return Info{}, err
	}
	defer func() { _ = tx.Rollback() }()
	if _, err := tx.ExecContext(ctx, `INSERT INTO wa_connection(id,url,enc_key,enc_secret,allow_private,created_at) VALUES('main',?,?,?,?,?)
		ON CONFLICT(id) DO UPDATE SET url=excluded.url, enc_key=excluded.enc_key, enc_secret=excluded.enc_secret, allow_private=excluded.allow_private`, u, ek, es, p, s.Now().Unix()); err != nil {
		return Info{}, err
	}
	if _, err := tx.ExecContext(ctx, `DELETE FROM wa_webhooks`); err != nil {
		return Info{}, err
	}
	if err := tx.Commit(); err != nil {
		return Info{}, err
	}
	return s.Info(ctx)
}

// Info returns the current connection.
func (s *Service) Info(ctx context.Context) (Info, error) {
	out := Info{Webhooks: map[string]string{}, Status: map[string]string{}}
	var priv int
	err := s.DB.QueryRowContext(ctx, `SELECT url,allow_private FROM wa_connection WHERE id='main'`).Scan(&out.URL, &priv)
	if errors.Is(err, sql.ErrNoRows) {
		return out, nil
	}
	if err != nil {
		return out, err
	}
	out.Connected, out.AllowPrivate = true, priv == 1
	rows, err := s.DB.QueryContext(ctx, `SELECT session,webhook_id FROM wa_webhooks`)
	if err != nil {
		return out, err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var a, b string
		if err := rows.Scan(&a, &b); err != nil {
			return out, err
		}
		out.Webhooks[a] = b
	}
	s.mu.Lock()
	for k, v := range s.stat {
		out.Status[k] = v
	}
	s.mu.Unlock()
	return out, rows.Err()
}

// Disconnect removes the stored connection (best effort: webhooks at OpenWA are deleted too).
func (s *Service) Disconnect(ctx context.Context) error {
	c, err := s.load(ctx)
	if errors.Is(err, ErrNotConnected) {
		return nil
	}
	if err != nil {
		return err
	}
	rows, err := s.DB.QueryContext(ctx, `SELECT session,webhook_id FROM wa_webhooks`)
	if err == nil {
		type sw struct{ s, w string }
		var list []sw
		for rows.Next() {
			var x sw
			if rows.Scan(&x.s, &x.w) == nil {
				list = append(list, x)
			}
		}
		_ = rows.Close()
		for _, x := range list {
			_, _, _, _ = s.do(ctx, c, http.MethodDelete, "/api/sessions/"+url.PathEscape(x.s)+"/webhooks/"+url.PathEscape(x.w), "", nil, "")
		}
	}
	for _, q := range []string{`DELETE FROM wa_webhooks`, `DELETE FROM wa_connection`} {
		if _, err := s.DB.ExecContext(ctx, q); err != nil {
			return err
		}
	}
	s.mu.Lock()
	s.stat = map[string]string{}
	s.mu.Unlock()
	return nil
}

// Proxy forwards one allowlisted call. Sending is rate limited.
func (s *Service) Proxy(ctx context.Context, method, path, rawQuery string, body []byte, ctype string) (int, []byte, string, error) {
	if !Allowed(method, path) || len(body) > maxBody || strings.ContainsAny(rawQuery, "\r\n") {
		return 0, nil, "", ErrNotAllowed
	}
	if _, err := url.ParseQuery(rawQuery); err != nil {
		return 0, nil, "", ErrNotAllowed
	}
	c, err := s.load(ctx)
	if err != nil {
		return 0, nil, "", err
	}
	if IsSend(method, path) {
		if !s.allowSend() {
			return 0, nil, "", ErrRate
		}
	}
	return s.do(ctx, c, method, path, rawQuery, body, ctype)
}

func (s *Service) allowSend() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	now := s.Now()
	keep := s.sends[:0]
	for _, t := range s.sends {
		if now.Sub(t) < time.Minute {
			keep = append(keep, t)
		}
	}
	s.sends = keep
	if len(s.sends) >= sendLimit {
		return false
	}
	s.sends = append(s.sends, now)
	return true
}

// EnsureWebhook registers (once) a webhook for a session pointing at publicURL with the HMAC secret and tests it (WA-01 step 4).
func (s *Service) EnsureWebhook(ctx context.Context, session, publicURL string) (id string, tested bool, err error) {
	if session == "" || strings.ContainsAny(session, "/?#") || !strings.HasPrefix(publicURL, "http") {
		return "", false, ErrBadConfig
	}
	c, err := s.load(ctx)
	if err != nil {
		return "", false, err
	}
	err = s.DB.QueryRowContext(ctx, `SELECT webhook_id FROM wa_webhooks WHERE session=?`, session).Scan(&id)
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return "", false, err
	}
	if id == "" {
		body, _ := json.Marshal(map[string]any{"url": publicURL, "events": WebhookEvents, "secret": string(c.secret)})
		code, b, _, err := s.do(ctx, c, http.MethodPost, "/api/sessions/"+url.PathEscape(session)+"/webhooks", "", body, "application/json")
		if err != nil {
			return "", false, err
		}
		if code >= 300 {
			return "", false, ErrUpstream
		}
		var r struct {
			ID   any `json:"id"`
			Data struct {
				ID any `json:"id"`
			} `json:"data"`
		}
		_ = json.Unmarshal(b, &r)
		id = fmt.Sprint(firstNonNil(r.ID, r.Data.ID))
		if id == "" || id == "<nil>" {
			return "", false, ErrUpstream
		}
		if _, err := s.DB.ExecContext(ctx, `INSERT OR REPLACE INTO wa_webhooks(session,webhook_id,created_at) VALUES(?,?,?)`, session, id, s.Now().Unix()); err != nil {
			return "", false, err
		}
	}
	code, _, _, err := s.do(ctx, c, http.MethodPost, "/api/sessions/"+url.PathEscape(session)+"/webhooks/"+url.PathEscape(id)+"/test", "", []byte(`{}`), "application/json")
	return id, err == nil && code < 300, nil
}

func firstNonNil(v ...any) any {
	for _, x := range v {
		if x != nil {
			return x
		}
	}
	return nil
}

// Verify checks the HMAC-SHA256 of body against the header value (hex, optionally "sha256=" prefixed) in constant time.
func (s *Service) Verify(ctx context.Context, body []byte, sig string) error {
	c, err := s.load(ctx)
	if err != nil {
		return ErrSignature
	}
	sig = strings.TrimPrefix(strings.TrimSpace(sig), "sha256=")
	got, err := hex.DecodeString(sig)
	if err != nil {
		return ErrSignature
	}
	m := hmac.New(sha256.New, []byte(string(c.secret)))
	m.Write(body)
	if !hmac.Equal(m.Sum(nil), got) {
		return ErrSignature
	}
	return nil
}

type hookEvent struct {
	ID      string          `json:"id"`
	Event   string          `json:"event"`
	Session string          `json:"session"`
	Data    json.RawMessage `json:"data"`
}

// Ingest handles a verified webhook body: duplicates (by event or message id) are dropped, status changes are remembered, and the event
// is pushed to the browser (WA-35, WA-44).
func (s *Service) Ingest(ctx context.Context, body []byte) (bool, error) {
	var e hookEvent
	if json.Unmarshal(body, &e) != nil || e.Event == "" || len(e.Event) > 64 {
		return false, ErrBadConfig
	}
	key := e.ID
	if key == "" {
		sum := sha256.Sum256(body)
		key = hex.EncodeToString(sum[:])
	}
	key = e.Event + ":" + key
	res, err := s.DB.ExecContext(ctx, `INSERT OR IGNORE INTO wa_seen(id,at) VALUES(?,?)`, key, s.Now().Unix())
	if err != nil {
		return false, err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return false, nil
	}
	if strings.HasPrefix(e.Event, "session.") && e.Session != "" {
		var d struct {
			Status string `json:"status"`
		}
		_ = json.Unmarshal(e.Data, &d)
		st := d.Status
		switch e.Event {
		case "session.disconnected":
			st = "disconnected"
		case "session.qr":
			st = "qr"
		case "session.reconnect_loop":
			st = "reconnecting"
		}
		if st != "" {
			s.mu.Lock()
			s.stat[e.Session] = st
			s.mu.Unlock()
		}
	}
	if s.Hub != nil {
		s.Hub.Publish("wa", body)
	}
	return true, nil
}

// Prune removes old dedupe rows.
func (s *Service) Prune(ctx context.Context) {
	_, _ = s.DB.ExecContext(ctx, `DELETE FROM wa_seen WHERE at < ?`, s.Now().Add(-48*time.Hour).Unix())
}

// Statuses returns the last known session statuses (System status, WA-40).
func (s *Service) Statuses() map[string]string {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make(map[string]string, len(s.stat))
	for k, v := range s.stat {
		out[k] = v
	}
	return out
}
