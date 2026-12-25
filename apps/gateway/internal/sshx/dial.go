// Package sshx is the gateway's SSH engine: authentication, jump chains, host key policy, long-lived
// terminal sessions that survive browser disconnects, and session recording (blueprint §5.3–5.7, §8.3).
package sshx

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/netip"
	"strconv"
	"syscall"
	"time"

	"golang.org/x/crypto/ssh"
)

// MaxHops is the longest allowed chain including the target (SSH-23: up to 5 hops).
const MaxHops = 5

// Errors surfaced to clients as stable codes.
var (
	ErrHostKeyChanged  = errors.New("sshx: host key changed")
	ErrHostKeyRejected = errors.New("sshx: host key not accepted")
	ErrTooManyHops     = errors.New("sshx: too many hops")
	ErrBadTarget       = errors.New("sshx: target not allowed")
	ErrAuthFailed      = errors.New("sshx: authentication failed")
)

// Auth holds the credentials for one hop. They come from the browser (decrypted vault) per connection and are
// never persisted or logged by the gateway.
type Auth struct {
	Password    string
	PrivateKey  string
	Passphrase  string
	Certificate string
	Interactive bool // allow keyboard-interactive
}

// Hop is one server in a chain; the last hop is the target.
type Hop struct {
	Address string
	Port    int
	User    string
	Auth    Auth
	// KnownFingerprints are the SHA256 fingerprints the vault holds for this host. Empty = never seen (TOFU).
	KnownFingerprints []string
}

// Prompter asks the browser for decisions during the handshake.
type Prompter interface {
	// HostKey is called only for unknown keys; changed keys are blocked before reaching the user.
	HostKey(ctx context.Context, hop int, fingerprint, keyType string) (bool, error)
	// Interactive answers keyboard-interactive challenges.
	Interactive(ctx context.Context, name, instruction string, questions []string, echos []bool) ([]string, error)
	// Changed notifies the browser that a key mismatch blocked the connection.
	Changed(hop int, fingerprint, keyType string)
}

// DialPolicy decides which addresses the gateway may connect to.
type DialPolicy struct {
	AllowLoopback bool // tests and local development only
	AllowPrivate  bool
}

// Control rejects dangerous destinations after DNS resolution (defeats rebinding): loopback, link-local
// (cloud metadata 169.254.169.254), unspecified and multicast. Private ranges are allowed because users manage
// their own servers on private networks.
func (p DialPolicy) Control(_, address string, _ syscall.RawConn) error {
	host, _, err := net.SplitHostPort(address)
	if err != nil {
		return ErrBadTarget
	}
	ip, err := netip.ParseAddr(host)
	if err != nil {
		return ErrBadTarget
	}
	ip = ip.Unmap()
	switch {
	case ip.IsLoopback() && !p.AllowLoopback,
		ip.IsLinkLocalUnicast(), ip.IsLinkLocalMulticast(), ip.IsMulticast(), ip.IsUnspecified():
		return ErrBadTarget
	}
	return nil
}

// Chain is an established connection chain; Close closes every hop.
type Chain struct {
	Clients []*ssh.Client
	Method  string // auth methods offered to the target, e.g. "key" or "password+key"
}

// Target returns the final client.
func (c *Chain) Target() *ssh.Client { return c.Clients[len(c.Clients)-1] }

// Close closes the target first, then the jump hosts.
func (c *Chain) Close() {
	for i := len(c.Clients) - 1; i >= 0; i-- {
		_ = c.Clients[i].Close()
	}
}

// Dial connects through hops[0] → … → hops[n-1].
func Dial(ctx context.Context, hops []Hop, pol DialPolicy, pr Prompter, timeout time.Duration) (*Chain, error) {
	if len(hops) == 0 {
		return nil, ErrBadTarget
	}
	if len(hops) > MaxHops {
		return nil, ErrTooManyHops
	}
	if timeout <= 0 {
		timeout = 15 * time.Second
	}
	chain := &Chain{}
	var prev *ssh.Client
	for i, h := range hops {
		cfg, method, err := clientConfig(ctx, i, h, pr, timeout)
		if err != nil {
			chain.Close()
			return nil, err
		}
		if i == len(hops)-1 {
			chain.Method = method
		}
		addr := net.JoinHostPort(h.Address, strconv.Itoa(portOr(h.Port)))
		var conn net.Conn
		if prev == nil {
			d := net.Dialer{Timeout: timeout, ControlContext: func(_ context.Context, n, a string, c syscall.RawConn) error { return pol.Control(n, a, c) }}
			conn, err = d.DialContext(ctx, "tcp", addr)
		} else {
			// Jump hops resolve the next address on the previous server; the policy still checks literal IPs.
			if ip, perr := netip.ParseAddr(h.Address); perr == nil {
				if cerr := pol.Control("tcp", net.JoinHostPort(ip.String(), "22"), nil); cerr != nil {
					chain.Close()
					return nil, cerr
				}
			}
			conn, err = prev.DialContext(ctx, "tcp", addr)
		}
		if err != nil {
			chain.Close()
			if errors.Is(err, ErrBadTarget) {
				return nil, ErrBadTarget
			}
			return nil, fmt.Errorf("connect %s: %w", sanitize(h.Address), err)
		}
		c, chans, reqs, err := ssh.NewClientConn(conn, addr, cfg)
		if err != nil {
			_ = conn.Close()
			chain.Close()
			return nil, mapErr(err)
		}
		prev = ssh.NewClient(c, chans, reqs)
		chain.Clients = append(chain.Clients, prev)
	}
	return chain, nil
}

func portOr(p int) int {
	if p <= 0 || p > 65535 {
		return 22
	}
	return p
}

func sanitize(s string) string {
	if len(s) > 255 {
		return s[:255]
	}
	return s
}

func mapErr(err error) error {
	var (
		changed *hostKeyErr
	)
	switch {
	case errors.As(err, &changed):
		return changed.err
	case errors.Is(err, ErrHostKeyRejected), errors.Is(err, ErrHostKeyChanged):
		return err
	}
	return fmt.Errorf("%w: %v", ErrAuthFailed, err)
}

type hostKeyErr struct{ err error }

func (e *hostKeyErr) Error() string { return e.err.Error() }
func (e *hostKeyErr) Unwrap() error { return e.err }

func clientConfig(ctx context.Context, idx int, h Hop, pr Prompter, timeout time.Duration) (*ssh.ClientConfig, string, error) {
	var methods []ssh.AuthMethod
	var names []string
	if h.Auth.PrivateKey != "" {
		signer, err := parseSigner(h.Auth)
		if err != nil {
			return nil, "", err
		}
		methods = append(methods, ssh.PublicKeys(signer))
		names = append(names, "key")
	}
	if h.Auth.Password != "" {
		pw := h.Auth.Password
		methods = append(methods, ssh.PasswordCallback(func() (string, error) { return pw, nil }))
		names = append(names, "password")
		// Many servers only offer keyboard-interactive for password logins.
		methods = append(methods, ssh.KeyboardInteractive(func(_, _ string, qs []string, _ []bool) ([]string, error) {
			a := make([]string, len(qs))
			for i := range a {
				a[i] = pw
			}
			return a, nil
		}))
	}
	if h.Auth.Interactive && pr != nil {
		methods = append(methods, ssh.KeyboardInteractive(func(name, instr string, qs []string, echos []bool) ([]string, error) {
			return pr.Interactive(ctx, name, instr, qs, echos)
		}))
		names = append(names, "keyboard-interactive")
	}
	if len(methods) == 0 {
		return nil, "", fmt.Errorf("%w: no credentials", ErrAuthFailed)
	}
	method := ""
	for i, n := range names {
		if i > 0 {
			method += "+"
		}
		method += n
	}
	return &ssh.ClientConfig{
		User:    h.User,
		Auth:    methods,
		Timeout: timeout,
		HostKeyCallback: func(_ string, _ net.Addr, key ssh.PublicKey) error {
			fp := ssh.FingerprintSHA256(key)
			for _, k := range h.KnownFingerprints {
				if k == fp {
					return nil
				}
			}
			if len(h.KnownFingerprints) > 0 { // SSH-41: a different key than the one we trusted = blocked
				if pr != nil {
					pr.Changed(idx, fp, key.Type())
				}
				return &hostKeyErr{ErrHostKeyChanged}
			}
			if pr == nil {
				return &hostKeyErr{ErrHostKeyRejected}
			}
			ok, err := pr.HostKey(ctx, idx, fp, key.Type())
			if err != nil || !ok {
				return &hostKeyErr{ErrHostKeyRejected}
			}
			return nil
		},
	}, method, nil
}

func parseSigner(a Auth) (ssh.Signer, error) {
	var signer ssh.Signer
	var err error
	if a.Passphrase != "" {
		signer, err = ssh.ParsePrivateKeyWithPassphrase([]byte(a.PrivateKey), []byte(a.Passphrase))
	} else {
		signer, err = ssh.ParsePrivateKey([]byte(a.PrivateKey))
	}
	if err != nil {
		return nil, fmt.Errorf("%w: invalid private key", ErrAuthFailed)
	}
	if a.Certificate != "" {
		pub, _, _, _, perr := ssh.ParseAuthorizedKey([]byte(a.Certificate))
		cert, ok := pub.(*ssh.Certificate)
		if perr != nil || !ok {
			return nil, fmt.Errorf("%w: invalid certificate", ErrAuthFailed)
		}
		if signer, err = ssh.NewCertSigner(cert, signer); err != nil {
			return nil, fmt.Errorf("%w: certificate does not match key", ErrAuthFailed)
		}
	}
	return signer, nil
}
