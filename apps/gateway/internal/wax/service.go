// Package wax talks to the owner's OpenWA instance (WhatsApp, blueprint §6.8). The API key is sealed with the
// server KEK and never leave the gateway; the browser only reaches an allowlisted subset of OpenWA through the gateway.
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
	ErrNotAllowed   = errors.New("wax: call is not allowed")
	ErrRate         = errors.New("wax: send rate limit reached")
)

const (
	maxBody   = 32 << 20 // media is sent as base64 inside JSON
	maxRead   = 32 << 20
	sendLimit = 30 // messages per minute (WA-46)
)

// Service stores the connection and forwards calls.
type Service struct {
	DB     *sql.DB
	Env    *crypto.Envelope
	Public *http.Client // public https instances
	Priv   *http.Client // self-hosted instances on private addresses (explicit, step-up protected flag)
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
}

type conn struct {
	url     string
	key     string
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
	var ek []byte
	var priv int
	err := s.DB.QueryRowContext(ctx, `SELECT url,enc_key,allow_private FROM wa_connection WHERE id='main'`).Scan(&u, &ek, &priv)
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
	return &conn{url: u, key: string(k), private: priv == 1}, nil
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

// Connect verifies and stores the connection.
func (s *Service) Connect(ctx context.Context, rawURL, key string, allowPrivate bool) (Info, error) {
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
		ON CONFLICT(id) DO UPDATE SET url=excluded.url, enc_key=excluded.enc_key, allow_private=excluded.allow_private`, u, ek, p, s.Now().Unix()); err != nil {
		return Info{}, err
	}
	return s.Info(ctx)
}

// Info returns the current connection.
func (s *Service) Info(ctx context.Context) (Info, error) {
	var out Info
	var priv int
	err := s.DB.QueryRowContext(ctx, `SELECT url,allow_private FROM wa_connection WHERE id='main'`).Scan(&out.URL, &priv)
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

type hookEvent struct {
	ID      string          `json:"id"`
	Event   string          `json:"event"`
	Session string          `json:"session"`
	Data    json.RawMessage `json:"data"`
}
