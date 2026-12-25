// Package mcptoken manages bearer tokens for the Trading MCP endpoint. Only the SHA-256 of a token is stored.
package mcptoken

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"errors"
	"net"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Scopes.
const (
	ScopeReadOnly          = "read_only"
	ScopeReadBacktestProps = "read_backtest_proposals"
)

// TokenPrefix starts every token.
const TokenPrefix = "nyx_mcp_"

const (
	randLen   = 40
	logKeep   = 500
	maxName   = 80
	rateLimit = 120
	rateWin   = time.Minute
)

// Errors.
var (
	ErrInvalid     = errors.New("mcptoken: invalid input")
	ErrNotFound    = errors.New("mcptoken: not found")
	ErrUnauth      = errors.New("mcptoken: invalid or revoked token")
	ErrRateLimited = errors.New("mcptoken: rate limit exceeded")
)

// Token is the public view of a token; it never holds the secret.
type Token struct {
	ID               string `json:"id"`
	Name             string `json:"name"`
	Prefix           string `json:"prefix"`
	Scope            string `json:"scope"`
	CreatedAt        int64  `json:"createdAt"`
	LastUsedAt       int64  `json:"lastUsedAt"`
	LastUsedIPMasked string `json:"lastUsedIpMasked"`
	RevokedAt        int64  `json:"revokedAt"`
	CallCount        int64  `json:"callCount"`
}

// Call is one row of the call log.
type Call struct {
	ID        int64  `json:"id"`
	TokenID   string `json:"tokenId"`
	TS        int64  `json:"ts"`
	Method    string `json:"method"`
	Tool      string `json:"tool"`
	Status    int    `json:"status"`
	LatencyMS int64  `json:"latencyMs"`
}

// Service stores tokens.
type Service struct {
	DB  *sql.DB
	Now func() time.Time

	// RateLimit requests per minute per token; 0 uses the default.
	RateLimit int

	mu   sync.Mutex
	hits map[string][]time.Time
}

// New returns a Service.
func New(db *sql.DB) *Service {
	return &Service{DB: db, Now: time.Now, hits: map[string][]time.Time{}}
}

// Hash returns the hex SHA-256 of a token.
func Hash(token string) string {
	sum := sha256.Sum256([]byte(token))
	return hex.EncodeToString(sum[:])
}

const base62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

func randomBase62(n int) (string, error) {
	out := make([]byte, 0, n)
	buf := make([]byte, n*2)
	for len(out) < n {
		if _, err := rand.Read(buf); err != nil {
			return "", err
		}
		for _, b := range buf {
			if b >= 248 { // 248 = 62*4: reject to avoid modulo bias
				continue
			}
			out = append(out, base62[int(b)%62])
			if len(out) == n {
				break
			}
		}
	}
	return string(out), nil
}

// ValidScope reports whether s is a known scope.
func ValidScope(s string) bool { return s == ScopeReadOnly || s == ScopeReadBacktestProps }

// Create makes a token and returns it with its plaintext, which is never retrievable again.
func (s *Service) Create(ctx context.Context, name, scope string) (Token, string, error) {
	name = strings.TrimSpace(name)
	if name == "" || len(name) > maxName || !ValidScope(scope) {
		return Token{}, "", ErrInvalid
	}
	body, err := randomBase62(randLen)
	if err != nil {
		return Token{}, "", err
	}
	idPart := make([]byte, 8)
	if _, err := rand.Read(idPart); err != nil {
		return Token{}, "", err
	}
	plain := TokenPrefix + body
	t := Token{
		ID: "mcp_" + hex.EncodeToString(idPart), Name: name, Prefix: plain[:8], Scope: scope,
		CreatedAt: s.Now().Unix(),
	}
	_, err = s.DB.ExecContext(ctx, `INSERT INTO mcp_tokens (id, name, prefix, token_hash, scope, created_at) VALUES (?,?,?,?,?,?)`,
		t.ID, t.Name, t.Prefix, Hash(plain), t.Scope, t.CreatedAt)
	if err != nil {
		return Token{}, "", err
	}
	return t, plain, nil
}

const cols = `id, name, prefix, scope, created_at, last_used_at, last_used_ip_masked, revoked_at, call_count`

func scan(sc interface{ Scan(...any) error }) (Token, error) {
	var t Token
	err := sc.Scan(&t.ID, &t.Name, &t.Prefix, &t.Scope, &t.CreatedAt, &t.LastUsedAt, &t.LastUsedIPMasked, &t.RevokedAt, &t.CallCount)
	return t, err
}

// List returns all tokens, newest first.
func (s *Service) List(ctx context.Context) ([]Token, error) {
	rows, err := s.DB.QueryContext(ctx, `SELECT `+cols+` FROM mcp_tokens ORDER BY created_at DESC, id`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []Token{}
	for rows.Next() {
		t, err := scan(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, t)
	}
	return out, rows.Err()
}

// Lookup resolves a plaintext bearer token by its hash. Revoked or unknown tokens give ErrUnauth.
func (s *Service) Lookup(ctx context.Context, plain string) (Token, error) {
	if !strings.HasPrefix(plain, TokenPrefix) || len(plain) != len(TokenPrefix)+randLen {
		return Token{}, ErrUnauth
	}
	t, err := scan(s.DB.QueryRowContext(ctx, `SELECT `+cols+` FROM mcp_tokens WHERE token_hash = ?`, Hash(plain)))
	if errors.Is(err, sql.ErrNoRows) {
		return Token{}, ErrUnauth
	}
	if err != nil {
		return Token{}, err
	}
	if t.RevokedAt != 0 {
		return Token{}, ErrUnauth
	}
	return t, nil
}

// Revoke disables a token. Revoking twice keeps the first timestamp.
func (s *Service) Revoke(ctx context.Context, id string) (Token, error) {
	res, err := s.DB.ExecContext(ctx, `UPDATE mcp_tokens SET revoked_at = CASE WHEN revoked_at = 0 THEN ? ELSE revoked_at END WHERE id = ?`, s.Now().Unix(), id)
	if err != nil {
		return Token{}, err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return Token{}, ErrNotFound
	}
	return scan(s.DB.QueryRowContext(ctx, `SELECT `+cols+` FROM mcp_tokens WHERE id = ?`, id))
}

// Allow applies the per-token sliding-window rate limit.
func (s *Service) Allow(tokenID string) bool {
	limit := s.RateLimit
	if limit <= 0 {
		limit = rateLimit
	}
	now := s.Now()
	s.mu.Lock()
	defer s.mu.Unlock()
	cut := now.Add(-rateWin)
	h := s.hits[tokenID][:0:0]
	for _, t := range s.hits[tokenID] {
		if t.After(cut) {
			h = append(h, t)
		}
	}
	if len(h) >= limit {
		s.hits[tokenID] = h
		return false
	}
	s.hits[tokenID] = append(h, now)
	return true
}

// MaskIP hides the host part of an address (a.b.c.x for IPv4, first three groups for IPv6).
func MaskIP(ip string) string {
	ip = strings.TrimSpace(ip)
	if h, _, err := net.SplitHostPort(ip); err == nil {
		ip = h
	}
	p := net.ParseIP(ip)
	if p == nil {
		return ""
	}
	if v4 := p.To4(); v4 != nil {
		return strconv.Itoa(int(v4[0])) + "." + strconv.Itoa(int(v4[1])) + "." + strconv.Itoa(int(v4[2])) + ".x"
	}
	full := p.To16()
	return net.IP(append(append([]byte{}, full[:6]...), make([]byte, 10)...)).String() + "/48"
}

// Touch records a use of the token.
func (s *Service) Touch(ctx context.Context, id, ip string) error {
	_, err := s.DB.ExecContext(ctx, `UPDATE mcp_tokens SET last_used_at = ?, last_used_ip_masked = ?, call_count = call_count + 1 WHERE id = ?`,
		s.Now().Unix(), MaskIP(ip), id)
	return err
}

// LogCall appends a call and trims the log to the newest 500 rows.
func (s *Service) LogCall(ctx context.Context, c Call) error {
	if c.TS == 0 {
		c.TS = s.Now().Unix()
	}
	res, err := s.DB.ExecContext(ctx, `INSERT INTO mcp_call_log (token_id, ts, method, tool, status, latency_ms) VALUES (?,?,?,?,?,?)`,
		c.TokenID, c.TS, c.Method, c.Tool, c.Status, c.LatencyMS)
	if err != nil {
		return err
	}
	id, err := res.LastInsertId()
	if err != nil {
		return err
	}
	_, err = s.DB.ExecContext(ctx, `DELETE FROM mcp_call_log WHERE id <= ?`, id-logKeep)
	return err
}

// Recent returns the newest n calls.
func (s *Service) Recent(ctx context.Context, n int) ([]Call, error) {
	rows, err := s.DB.QueryContext(ctx, `SELECT id, token_id, ts, method, tool, status, latency_ms FROM mcp_call_log ORDER BY id DESC LIMIT ?`, n)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []Call{}
	for rows.Next() {
		var c Call
		if err := rows.Scan(&c.ID, &c.TokenID, &c.TS, &c.Method, &c.Tool, &c.Status, &c.LatencyMS); err != nil {
			return nil, err
		}
		out = append(out, c)
	}
	return out, rows.Err()
}
