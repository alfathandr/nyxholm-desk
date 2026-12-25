// Package egress restricts outbound HTTP from the gateway (SSRF defence, blueprint §10.2 A01):
// only allow-listed hosts may be contacted, and connections to private, loopback, link-local and
// metadata addresses are refused at dial time (which also defeats DNS rebinding).
package egress

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/netip"
	"strings"
	"syscall"
	"time"
)

// ErrBlocked is returned when a request violates the egress policy.
var ErrBlocked = errors.New("egress: destination not allowed")

// DefaultHosts is the API allow-list from blueprint §10.2 A01 plus the services Fase 0 needs.
// Entries starting with "*." match any subdomain (not the apex).
var DefaultHosts = []string{
	"*.googleapis.com", "accounts.google.com", "oauth2.googleapis.com", "www.googleapis.com",
	"*.r2.cloudflarestorage.com", "api.cloudflare.com",
	"api.pwnedpasswords.com", // HIBP k-anonymity (ADR-0008)
	"api.github.com", "api.midtrans.com", "rdap.pandi.id", "rdap.org",
	"*.cloudflareaccess.com", // Access JWKS (JWT validation at the gateway)
}

// Policy decides which destinations are allowed.
type Policy struct {
	exact  map[string]struct{}
	suffix []string // ".example.com"
	// allowPrivate disables the private-IP block. Only for tests (AllowPrivateForTests).
	allowPrivate bool
	// anyPublic allows every hostname (still blocked from private/loopback/link-local addresses at dial time).
	// Used only for destinations the user does not control, e.g. RDAP registries and push services.
	anyPublic bool
}

// NewPolicy builds a policy from host patterns.
func NewPolicy(hosts ...string) *Policy {
	p := &Policy{exact: map[string]struct{}{}}
	for _, h := range hosts {
		h = strings.ToLower(strings.TrimSpace(h))
		switch {
		case h == "":
		case h == "*":
			p.anyPublic = true
		case strings.HasPrefix(h, "*."):
			p.suffix = append(p.suffix, h[1:])
		default:
			p.exact[h] = struct{}{}
		}
	}
	return p
}

// AllowPrivateForTests lets tests call httptest servers on loopback. Never used in production code paths.
func (p *Policy) AllowPrivateForTests() *Policy { p.allowPrivate = true; return p }

// AllowPrivateDestinations permits private addresses for a destination the owner explicitly approved with step-up
// (e.g. a self-hosted 9router on the same VPS). Never used for destinations the owner does not control.
func (p *Policy) AllowPrivateDestinations() *Policy { p.allowPrivate = true; return p }

// HostAllowed reports whether host (without port) matches the allow-list.
func (p *Policy) HostAllowed(host string) bool {
	host = strings.ToLower(strings.TrimSuffix(host, "."))
	if p.anyPublic {
		return true
	}
	if _, ok := p.exact[host]; ok {
		return true
	}
	for _, s := range p.suffix {
		if strings.HasSuffix(host, s) && len(host) > len(s) {
			return true
		}
	}
	return false
}

var blockedPrefixes = []netip.Prefix{
	netip.MustParsePrefix("0.0.0.0/8"),
	netip.MustParsePrefix("100.64.0.0/10"), // CGNAT
	netip.MustParsePrefix("192.0.0.0/24"),
	netip.MustParsePrefix("198.18.0.0/15"),
	netip.MustParsePrefix("240.0.0.0/4"),
	netip.MustParsePrefix("64:ff9b::/96"),
}

// IPBlocked reports whether ip must never be contacted.
func IPBlocked(ip netip.Addr) bool {
	ip = ip.Unmap()
	if !ip.IsValid() || ip.IsLoopback() || ip.IsPrivate() || ip.IsLinkLocalUnicast() || ip.IsLinkLocalMulticast() ||
		ip.IsMulticast() || ip.IsUnspecified() || ip.IsInterfaceLocalMulticast() {
		return true
	}
	for _, p := range blockedPrefixes {
		if p.Contains(ip) {
			return true
		}
	}
	return false // includes 169.254.169.254 via IsLinkLocalUnicast
}

// Client returns an http.Client that enforces the policy on every request, including redirects.
func (p *Policy) Client(timeout time.Duration) *http.Client {
	dialer := &net.Dialer{
		Timeout: 10 * time.Second,
		Control: func(_, address string, _ syscall.RawConn) error {
			if p.allowPrivate {
				return nil
			}
			ap, err := netip.ParseAddrPort(address)
			if err != nil {
				return fmt.Errorf("%w: unparsable address", ErrBlocked)
			}
			if IPBlocked(ap.Addr()) {
				return fmt.Errorf("%w: private address", ErrBlocked)
			}
			return nil
		},
	}
	tr := &http.Transport{
		Proxy:                 nil, // never use ambient proxies: the policy is the only gate
		DialContext:           func(ctx context.Context, n, a string) (net.Conn, error) { return dialer.DialContext(ctx, n, a) },
		TLSHandshakeTimeout:   10 * time.Second,
		ResponseHeaderTimeout: timeout,
		MaxIdleConns:          20,
		IdleConnTimeout:       60 * time.Second,
		ForceAttemptHTTP2:     true,
	}
	return &http.Client{
		Timeout:   timeout,
		Transport: &guard{p: p, next: tr},
		CheckRedirect: func(req *http.Request, via []*http.Request) error {
			if len(via) >= 5 {
				return errors.New("egress: too many redirects")
			}
			return p.check(req)
		},
	}
}

type guard struct {
	p    *Policy
	next http.RoundTripper
}

func (g *guard) RoundTrip(r *http.Request) (*http.Response, error) {
	if err := g.p.check(r); err != nil {
		return nil, err
	}
	return g.next.RoundTrip(r)
}

func (p *Policy) check(r *http.Request) error {
	if r.URL.Scheme != "https" && !p.allowPrivate {
		return fmt.Errorf("%w: scheme %q", ErrBlocked, r.URL.Scheme)
	}
	if !p.allowPrivate && !p.HostAllowed(r.URL.Hostname()) {
		return fmt.Errorf("%w: host %q", ErrBlocked, r.URL.Hostname())
	}
	return nil
}
