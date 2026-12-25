// Package revenue is the read-only Midtrans integration (blueprint §7.4): it only ever issues GET
// requests to a fixed allowlist of status paths, keeps an aggregate cache, and never moves money.
package revenue

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// Production and sandbox API hosts.
const (
	BaseProduction = "https://api.midtrans.com"
	BaseSandbox    = "https://api.sandbox.midtrans.com"
)

// Errors returned by the client.
var (
	ErrNotAllowed = errors.New("revenue: request is not on the read-only allowlist")
	ErrAuth       = errors.New("revenue: midtrans rejected the key")
	ErrNotFound   = errors.New("revenue: transaction not found")
	ErrUpstream   = errors.New("revenue: midtrans unavailable")
)

// readOnly is the second safety net after the key's own permissions (REV-03): only these GET paths are ever sent.
var readOnly = regexp.MustCompile(`^/v2/[A-Za-z0-9._~-]{1,100}/status$`)

// Tx is one transaction as reported by Midtrans, normalised.
type Tx struct {
	OrderID     string
	TxID        string
	Amount      int64
	Status      string
	Fraud       string
	PaymentType string
	CreatedAt   time.Time
	SettledAt   time.Time
}

// Client talks to Midtrans with a server/access key. HTTP should be an egress-restricted client.
type Client struct {
	Base string
	Key  string
	HTTP *http.Client
}

var jakarta = func() *time.Location {
	l, err := time.LoadLocation("Asia/Jakarta")
	if err != nil {
		return time.FixedZone("WIB", 7*3600)
	}
	return l
}()

// Jakarta returns the WIB location used for all day boundaries.
func Jakarta() *time.Location { return jakarta }

// get performs an allowlisted GET. Anything else is refused before leaving the process.
func (c *Client) get(ctx context.Context, path string) ([]byte, int, error) {
	if !readOnly.MatchString(path) {
		return nil, 0, ErrNotAllowed
	}
	u, err := url.Parse(c.Base)
	if err != nil || u.Scheme != "https" && !strings.HasPrefix(c.Base, "http://127.0.0.1") && !strings.HasPrefix(c.Base, "http://localhost") {
		return nil, 0, ErrNotAllowed
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, strings.TrimRight(c.Base, "/")+path, nil)
	if err != nil {
		return nil, 0, err
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set("Authorization", "Basic "+base64.StdEncoding.EncodeToString([]byte(c.Key+":")))
	hc := c.HTTP
	if hc == nil {
		hc = &http.Client{Timeout: 15 * time.Second}
	}
	resp, err := hc.Do(req)
	if err != nil {
		return nil, 0, fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	defer func() { _ = resp.Body.Close() }()
	b, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return nil, 0, fmt.Errorf("%w: %v", ErrUpstream, err)
	}
	return b, resp.StatusCode, nil
}

type statusBody struct {
	StatusCode  string `json:"status_code"`
	Message     string `json:"status_message"`
	TxID        string `json:"transaction_id"`
	OrderID     string `json:"order_id"`
	Gross       string `json:"gross_amount"`
	PaymentType string `json:"payment_type"`
	TxTime      string `json:"transaction_time"`
	TxStatus    string `json:"transaction_status"`
	Fraud       string `json:"fraud_status"`
	SettleTime  string `json:"settlement_time"`
}

// Status asks Midtrans for the authoritative state of one order. A notification payload is never trusted directly.
func (c *Client) Status(ctx context.Context, orderID string) (*Tx, error) {
	body, code, err := c.get(ctx, "/v2/"+url.PathEscape(orderID)+"/status")
	if err != nil {
		return nil, err
	}
	switch {
	case code == http.StatusUnauthorized || code == http.StatusForbidden:
		return nil, ErrAuth
	case code >= 500:
		return nil, ErrUpstream
	}
	var s statusBody
	if err := json.Unmarshal(body, &s); err != nil {
		return nil, fmt.Errorf("%w: bad response", ErrUpstream)
	}
	// Midtrans reports business errors inside a 200 envelope as status_code.
	switch s.StatusCode {
	case "401":
		return nil, ErrAuth
	case "404":
		return nil, ErrNotFound
	}
	if s.TxStatus == "" || s.OrderID == "" {
		return nil, ErrNotFound
	}
	amt, err := parseRupiah(s.Gross)
	if err != nil {
		return nil, fmt.Errorf("%w: bad amount", ErrUpstream)
	}
	tx := &Tx{OrderID: s.OrderID, TxID: s.TxID, Amount: amt, Status: s.TxStatus, Fraud: s.Fraud, PaymentType: s.PaymentType}
	tx.CreatedAt = parseWIB(s.TxTime)
	tx.SettledAt = parseWIB(s.SettleTime)
	if tx.CreatedAt.IsZero() {
		return nil, fmt.Errorf("%w: bad time", ErrUpstream)
	}
	return tx, nil
}

// Ping checks that the key can read: an unknown order must answer "not found", not an auth error.
func (c *Client) Ping(ctx context.Context) error {
	_, err := c.Status(ctx, "nyxholm-connection-test")
	if err == nil || errors.Is(err, ErrNotFound) {
		return nil
	}
	return err
}

// parseRupiah reads "150000.00" or "150000" as whole rupiah.
func parseRupiah(s string) (int64, error) {
	s = strings.TrimSpace(s)
	if i := strings.IndexByte(s, '.'); i >= 0 {
		s = s[:i]
	}
	n, err := strconv.ParseInt(s, 10, 64)
	if err != nil || n < 0 {
		return 0, errors.New("bad amount")
	}
	return n, nil
}

func parseWIB(s string) time.Time {
	if s == "" {
		return time.Time{}
	}
	t, err := time.ParseInLocation("2006-01-02 15:04:05", s, jakarta)
	if err != nil {
		return time.Time{}
	}
	return t
}
