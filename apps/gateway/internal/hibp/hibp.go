// Package hibp proxies the Have I Been Pwned range API (k-anonymity, ADR-0008). The browser sends only the
// first five hex characters of a SHA-1; the gateway forwards them (padded) and returns the suffix list.
package hibp

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"sync"
	"time"
)

const (
	// BaseURL is the HIBP API root.
	BaseURL  = "https://api.pwnedpasswords.com"
	maxBody  = 1 << 20
	cacheTTL = time.Hour
	maxCache = 256
)

var prefixRe = regexp.MustCompile(`^[0-9A-Fa-f]{5}$`)

// ErrPrefix is returned for an invalid prefix.
var ErrPrefix = errors.New("hibp: prefix must be 5 hex characters")

// ErrUpstream is returned when HIBP is unreachable.
var ErrUpstream = errors.New("hibp: upstream unavailable")

type entry struct {
	body string
	at   time.Time
}

// Client queries HIBP through the egress-restricted HTTP client.
type Client struct {
	base string
	http *http.Client
	now  func() time.Time

	mu    sync.Mutex
	cache map[string]entry
}

// New returns a Client. base is normally BaseURL.
func New(base string, c *http.Client) *Client {
	return &Client{base: base, http: c, now: time.Now, cache: map[string]entry{}}
}

// Range returns the `SUFFIX:COUNT` list for a 5-character SHA-1 prefix.
func (c *Client) Range(ctx context.Context, prefix string) (string, error) {
	if !prefixRe.MatchString(prefix) {
		return "", ErrPrefix
	}
	prefix = upper(prefix)
	c.mu.Lock()
	if e, ok := c.cache[prefix]; ok && c.now().Sub(e.at) < cacheTTL {
		c.mu.Unlock()
		return e.body, nil
	}
	c.mu.Unlock()

	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.base+"/range/"+prefix, nil)
	if err != nil {
		return "", err
	}
	req.Header.Set("Add-Padding", "true") // hides the real result size
	req.Header.Set("User-Agent", "nyxholm-gateway")
	resp, err := c.http.Do(req)
	if err != nil {
		return "", fmt.Errorf("%w", ErrUpstream)
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		return "", ErrUpstream
	}
	b, err := io.ReadAll(io.LimitReader(resp.Body, maxBody+1))
	if err != nil || len(b) > maxBody {
		return "", ErrUpstream
	}
	body := string(b)
	c.mu.Lock()
	if len(c.cache) >= maxCache {
		c.cache = map[string]entry{}
	}
	c.cache[prefix] = entry{body: body, at: c.now()}
	c.mu.Unlock()
	return body, nil
}

func upper(s string) string {
	b := []byte(s)
	for i, ch := range b {
		if ch >= 'a' && ch <= 'f' {
			b[i] = ch - 32
		}
	}
	return string(b)
}
