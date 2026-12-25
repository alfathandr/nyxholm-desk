package cfx

import (
	"bytes"
	"context"
	"database/sql"
	hexcodec "encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
)

// Production API base.
const Base = "https://api.cloudflare.com/client/v4"

// Errors.
var (
	ErrNotFound   = errors.New("cfx: account not found")
	ErrBadToken   = errors.New("cfx: cloudflare rejected the token")
	ErrNotAllowed = errors.New("cfx: call is not allowed")
	ErrUpstream   = errors.New("cfx: cloudflare unavailable")
)

const maxBody = 2 << 20

// Service stores tokens and proxies allowlisted calls.
type Service struct {
	DB   *sql.DB
	Env  *crypto.Envelope
	HTTP *http.Client
	Log  *slog.Logger
	Now  func() time.Time
	// Base overrides the API base (tests, e2e).
	Base string
}

// New returns a Service.
func New(db *sql.DB, env *crypto.Envelope, hc *http.Client, log *slog.Logger) *Service {
	return &Service{DB: db, Env: env, HTTP: hc, Log: log, Now: time.Now, Base: Base}
}

func aad(id string) []byte { return []byte("cf:" + id) }

// Account is a stored token (never including the token).
type Account struct {
	ID        string      `json:"id"`
	Label     string      `json:"label"`
	Accounts  []CFAccount `json:"accounts"`
	CreatedAt int64       `json:"createdAt"`
}

// CFAccount is a Cloudflare account visible to a token.
type CFAccount struct {
	ID   string `json:"id"`
	Name string `json:"name"`
}

func (s *Service) call(ctx context.Context, token, method, path, rawQuery string, body io.Reader, ctype string) (int, []byte, string, error) {
	u := strings.TrimRight(s.Base, "/") + path
	if rawQuery != "" {
		u += "?" + rawQuery
	}
	req, err := http.NewRequestWithContext(ctx, method, u, body)
	if err != nil {
		return 0, nil, "", err
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Accept", "application/json")
	if ctype != "" {
		req.Header.Set("Content-Type", ctype)
	}
	resp, err := s.HTTP.Do(req)
	if err != nil {
		return 0, nil, "", fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	defer func() { _ = resp.Body.Close() }()
	b, err := io.ReadAll(io.LimitReader(resp.Body, 8<<20))
	if err != nil {
		return 0, nil, "", ErrUpstream
	}
	return resp.StatusCode, b, resp.Header.Get("Content-Type"), nil
}

type envelope struct {
	Success bool            `json:"success"`
	Result  json.RawMessage `json:"result"`
}

// Add verifies a token, discovers its accounts and stores it sealed (CF-01).
func (s *Service) Add(ctx context.Context, label, token string) (Account, error) {
	return s.AddWithAccount(ctx, label, token, "")
}

// AddWithAccount verifies an account-scoped token using its Cloudflare account ID.
func (s *Service) AddWithAccount(ctx context.Context, label, token, accountID string) (Account, error) {
	label, token = strings.TrimSpace(label), strings.TrimSpace(token)
	if label == "" || len(label) > 80 || len(token) < 20 || len(token) > 300 {
		return Account{}, ErrBadToken
	}
	list, err := s.discoverAccounts(ctx, token, label, strings.ToLower(strings.TrimSpace(accountID)))
	if err != nil {
		return Account{}, err
	}
	id := uuid.NewString()
	enc, err := s.Env.Seal([]byte(token), aad(id))
	if err != nil {
		return Account{}, err
	}
	ab, _ := json.Marshal(list)
	now := s.Now().Unix()
	if _, err := s.DB.ExecContext(ctx, `INSERT INTO cf_accounts(id,label,enc_token,accounts,created_at) VALUES(?,?,?,?,?)`, id, label, enc, string(ab), now); err != nil {
		return Account{}, err
	}
	return Account{ID: id, Label: label, Accounts: nonNil(list), CreatedAt: now}, nil
}

func (s *Service) discoverAccounts(ctx context.Context, token, label, accountID string) ([]CFAccount, error) {
	if accountID != "" {
		raw, err := hexcodec.DecodeString(accountID)
		if err != nil || len(raw) != 16 {
			return nil, ErrBadToken
		}
		accountPath := "/accounts/" + accountID
		code, b, _, err := s.call(ctx, token, http.MethodGet, accountPath+"/tokens/verify", "", nil, "")
		if err != nil {
			return nil, err
		}
		var verified envelope
		if code != http.StatusOK || json.Unmarshal(b, &verified) != nil || !verified.Success {
			return nil, ErrBadToken
		}
		account := CFAccount{ID: accountID, Name: label}
		if status, body, _, err := s.call(ctx, token, http.MethodGet, accountPath, "", nil, ""); err == nil && status == http.StatusOK {
			var result envelope
			var found CFAccount
			if json.Unmarshal(body, &result) == nil && result.Success && json.Unmarshal(result.Result, &found) == nil && found.ID == accountID && found.Name != "" {
				account.Name = found.Name
			}
		}
		return []CFAccount{account}, nil
	}
	code, b, _, err := s.call(ctx, token, http.MethodGet, "/user/tokens/verify", "", nil, "")
	if err != nil {
		return nil, err
	}
	var verified envelope
	_ = json.Unmarshal(b, &verified)
	accCode, accBody, _, err := s.call(ctx, token, http.MethodGet, "/accounts", "", nil, "")
	if err != nil {
		return nil, err
	}
	var accounts envelope
	_ = json.Unmarshal(accBody, &accounts)
	if !(code == http.StatusOK && verified.Success) && !(accCode == http.StatusOK && accounts.Success) {
		return nil, ErrBadToken
	}
	var list []CFAccount
	_ = json.Unmarshal(accounts.Result, &list)
	return nonNil(list), nil
}

func nonNil(l []CFAccount) []CFAccount {
	if l == nil {
		return []CFAccount{}
	}
	return l
}

// List returns stored accounts without tokens.
func (s *Service) List(ctx context.Context) ([]Account, error) {
	rows, err := s.DB.QueryContext(ctx, `SELECT id,label,accounts,created_at FROM cf_accounts ORDER BY created_at, id`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []Account{}
	for rows.Next() {
		var a Account
		var ab string
		if err := rows.Scan(&a.ID, &a.Label, &ab, &a.CreatedAt); err != nil {
			return nil, err
		}
		_ = json.Unmarshal([]byte(ab), &a.Accounts)
		a.Accounts = nonNil(a.Accounts)
		out = append(out, a)
	}
	return out, rows.Err()
}

// Delete removes a stored token.
func (s *Service) Delete(ctx context.Context, id string) error {
	res, err := s.DB.ExecContext(ctx, `DELETE FROM cf_accounts WHERE id=?`, id)
	if err != nil {
		return err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return ErrNotFound
	}
	return nil
}

func (s *Service) token(ctx context.Context, id string) (string, error) {
	var enc []byte
	err := s.DB.QueryRowContext(ctx, `SELECT enc_token FROM cf_accounts WHERE id=?`, id).Scan(&enc)
	if errors.Is(err, sql.ErrNoRows) {
		return "", ErrNotFound
	}
	if err != nil {
		return "", err
	}
	t, err := s.Env.Open(enc, aad(id))
	return string(t), err
}

// Proxy forwards one allowlisted call. `path` is relative to /client/v4. The token never leaves the gateway.
func (s *Service) Proxy(ctx context.Context, accountID, method, path, rawQuery string, body []byte, ctype string) (int, []byte, string, error) {
	if !Allowed(method, path) {
		return 0, nil, "", ErrNotAllowed
	}
	if len(body) > maxBody {
		return 0, nil, "", ErrNotAllowed
	}
	if strings.ContainsAny(rawQuery, "\r\n") {
		return 0, nil, "", ErrNotAllowed
	}
	if _, err := url.ParseQuery(rawQuery); err != nil {
		return 0, nil, "", ErrNotAllowed
	}
	tok, err := s.token(ctx, accountID)
	if err != nil {
		return 0, nil, "", err
	}
	var rd io.Reader
	if len(body) > 0 {
		rd = bytes.NewReader(body)
	}
	return s.call(ctx, tok, method, path, rawQuery, rd, ctype)
}

// get is an internal authenticated GET returning the decoded `result`.
func (s *Service) get(ctx context.Context, tok, path, q string, out any) error {
	code, b, _, err := s.call(ctx, tok, http.MethodGet, path, q, nil, "")
	if err != nil {
		return err
	}
	if code != 200 {
		return ErrUpstream
	}
	var e envelope
	if json.Unmarshal(b, &e) != nil || !e.Success {
		return ErrUpstream
	}
	return json.Unmarshal(e.Result, out)
}
