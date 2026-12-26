// Package wax talks to the owner's OpenWA instance (WhatsApp, blueprint §6.8). The API key is sealed with the
// server KEK and never leaves the gateway. Nyxholm only lists the sessions and sends text; the browser cannot reach
// OpenWA through the gateway.
package wax

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
)

// Errors.
var (
	ErrNotConnected = errors.New("wax: whatsapp is not connected")
	ErrBadConfig    = errors.New("wax: invalid connection settings")
	ErrRejected     = errors.New("wax: openwa rejected the API key")
	ErrUpstream     = errors.New("wax: openwa unavailable")
	ErrNoSession    = errors.New("wax: no such whatsapp session")
	ErrRefused      = errors.New("wax: openwa refused the message")
	ErrRate         = errors.New("wax: send rate limit reached")
)

const (
	maxRead   = 4 << 20
	sendLimit = 30 // messages per minute, of all users together
)

// Service stores the connection and forwards calls.
type Service struct {
	DB     *sql.DB
	Env    *crypto.Envelope
	Public *http.Client // public https instances
	Priv   *http.Client // self-hosted instances on private addresses (explicit flag, admin only)
	Now    func() time.Time

	mu    sync.Mutex
	sends []time.Time
}

// New returns a Service.
func New(db *sql.DB, env *crypto.Envelope, pub, priv *http.Client) *Service {
	return &Service{DB: db, Env: env, Public: pub, Priv: priv, Now: time.Now}
}

func aad(what string) []byte { return []byte("wa:" + what) }

// Info is the connection as shown to the browser (never including secrets).
type Info struct {
	Connected    bool   `json:"connected"`
	URL          string `json:"url,omitempty"`
	AllowPrivate bool   `json:"allowPrivate,omitempty"`
	Session      string `json:"session,omitempty"` // the session that sends, "" until the admin chose one
}

// Ready reports whether a message can be sent.
func (i Info) Ready() bool { return i.Connected && i.Session != "" }

type conn struct {
	url     string
	key     string
	session string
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
	var u, session string
	var ek []byte
	var priv int
	err := s.DB.QueryRowContext(ctx, `SELECT url,enc_key,allow_private,session FROM wa_connection WHERE id='main'`).Scan(&u, &ek, &priv, &session)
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
	return &conn{url: u, key: string(k), private: priv == 1, session: session}, nil
}

func (s *Service) do(ctx context.Context, c *conn, method, path string, body []byte) (int, []byte, error) {
	var rd io.Reader
	if len(body) > 0 {
		rd = bytes.NewReader(body)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.url+path, rd)
	if err != nil {
		return 0, nil, err
	}
	req.Header.Set("X-API-Key", c.key)
	req.Header.Set("Accept", "application/json")
	if len(body) > 0 {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := s.client(c.private).Do(req) // #nosec G704 -- host is the owner's registered OpenWA URL; egress policy blocks private ranges unless explicitly allowed
	if err != nil {
		return 0, nil, fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	defer func() { _ = resp.Body.Close() }()
	b, err := io.ReadAll(io.LimitReader(resp.Body, maxRead))
	if err != nil {
		return 0, nil, ErrUpstream
	}
	return resp.StatusCode, b, nil
}

// Test checks an URL and key without storing anything. An empty key tests the stored connection.
func (s *Service) Test(ctx context.Context, rawURL, key string, allowPrivate bool) (version string, err error) {
	if key == "" {
		c, err := s.load(ctx)
		if err != nil {
			return "", err
		}
		return s.check(ctx, c)
	}
	u, err := normalizeURL(rawURL, allowPrivate)
	if err != nil || len(key) < 4 || len(key) > 300 {
		return "", ErrBadConfig
	}
	return s.check(ctx, &conn{url: u, key: key, private: allowPrivate})
}

func (s *Service) check(ctx context.Context, c *conn) (version string, err error) {
	code, b, err := s.do(ctx, c, http.MethodGet, "/api/health", nil)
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
	code, _, err = s.do(ctx, c, http.MethodPost, "/api/auth/validate", []byte(`{}`))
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

// Connect verifies and stores the connection. The chosen session stays as long as the address does.
func (s *Service) Connect(ctx context.Context, rawURL, key string, allowPrivate bool) (Info, error) {
	if key == "" {
		return Info{}, ErrBadConfig
	}
	if _, err := s.Test(ctx, rawURL, key, allowPrivate); err != nil {
		return Info{}, err
	}
	u, _ := normalizeURL(rawURL, allowPrivate)
	ek, err := s.Env.Seal([]byte(key), aad("key"))
	if err != nil {
		return Info{}, err
	}
	p := 0
	if allowPrivate {
		p = 1
	}
	if _, err := s.DB.ExecContext(ctx, `INSERT INTO wa_connection(id,url,enc_key,allow_private,created_at) VALUES('main',$1,$2,$3,$4)
		ON CONFLICT(id) DO UPDATE SET url=excluded.url, enc_key=excluded.enc_key, allow_private=excluded.allow_private,
		session=CASE WHEN wa_connection.url = excluded.url THEN wa_connection.session ELSE '' END`, u, ek, p, s.Now().Unix()); err != nil {
		return Info{}, err
	}
	return s.Info(ctx)
}

// Info returns the current connection.
func (s *Service) Info(ctx context.Context) (Info, error) {
	var out Info
	var priv int
	err := s.DB.QueryRowContext(ctx, `SELECT url,allow_private,session FROM wa_connection WHERE id='main'`).Scan(&out.URL, &priv, &out.Session)
	if errors.Is(err, sql.ErrNoRows) {
		return out, nil
	}
	if err != nil {
		return out, err
	}
	out.Connected, out.AllowPrivate = true, priv == 1
	return out, nil
}

// Disconnect removes the stored connection.
func (s *Service) Disconnect(ctx context.Context) error {
	_, err := s.DB.ExecContext(ctx, `DELETE FROM wa_connection`)
	return err
}

// Session is one WhatsApp number paired with OpenWA.
type Session struct {
	ID     string `json:"id"`
	Name   string `json:"name"`
	Phone  string `json:"phone,omitempty"`
	Status string `json:"status"` // connected | connecting | qr | stopped | disconnected
}

// Sessions lists the sessions of the connected OpenWA.
func (s *Service) Sessions(ctx context.Context) ([]Session, error) {
	c, err := s.load(ctx)
	if err != nil {
		return nil, err
	}
	code, body, err := s.do(ctx, c, http.MethodGet, "/api/sessions", nil)
	if err != nil {
		return nil, err
	}
	switch {
	case code == http.StatusUnauthorized || code == http.StatusForbidden:
		return nil, ErrRejected
	case code != http.StatusOK:
		return nil, ErrUpstream
	}
	return parseSessions(body), nil
}

// UseSession makes id the session that sends. It has to exist in OpenWA.
func (s *Service) UseSession(ctx context.Context, id string) (Info, error) {
	list, err := s.Sessions(ctx)
	if err != nil {
		return Info{}, err
	}
	if !slices.ContainsFunc(list, func(x Session) bool { return x.ID == id }) {
		return Info{}, ErrNoSession
	}
	if _, err := s.DB.ExecContext(ctx, `UPDATE wa_connection SET session=$1 WHERE id='main'`, id); err != nil {
		return Info{}, err
	}
	return s.Info(ctx)
}

// SendText sends text to a phone number (digits with country code) from the chosen session.
func (s *Service) SendText(ctx context.Context, number, text string) error {
	c, err := s.load(ctx)
	if err != nil {
		return err
	}
	if c.session == "" {
		return ErrNoSession
	}
	if !s.allowSend() {
		return ErrRate
	}
	path := "/api/sessions/" + url.PathEscape(c.session) + "/messages"
	msg := map[string]string{"chatId": number + "@c.us", "type": "text", "text": text}
	body, _ := json.Marshal(msg)
	code, out, err := s.do(ctx, c, http.MethodPost, path, body)
	if err == nil && (code == http.StatusNotFound || code == http.StatusMethodNotAllowed) {
		delete(msg, "type")
		body, _ = json.Marshal(msg)
		code, out, err = s.do(ctx, c, http.MethodPost, path+"/send-text", body)
	}
	if err != nil {
		return err
	}
	if code >= 300 {
		return fmt.Errorf("%w (%d): %.160s", ErrRefused, code, strings.TrimSpace(string(out)))
	}
	return nil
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
