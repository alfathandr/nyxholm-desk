package sshx

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"net"
	"strings"
	"sync"
	"time"

	"golang.org/x/crypto/ssh"
)

// TestResult is the outcome of a connection test (SSH-06).
type TestResult struct {
	DNS         string // ok | failed
	TCP         string // ok | failed | skipped
	HostKey     string // known | unknown | changed | skipped
	Fingerprint string
	KeyType     string
	Auth        string // ok | failed | skipped
	Error       string // stable code
	LatencyMS   int64
}

type probe struct {
	fp, kt string
	state  string
}

func (p *probe) HostKey(_ context.Context, _ int, fp, kt string) (bool, error) {
	p.fp, p.kt, p.state = fp, kt, "unknown"
	return false, nil // a test never trusts a new key and never sends credentials to an unverified host
}
func (p *probe) Interactive(context.Context, string, string, []string, []bool) ([]string, error) {
	return nil, ErrAuthFailed
}
func (p *probe) Changed(_ int, fp, kt string) { p.fp, p.kt, p.state = fp, kt, "changed" }

// Test checks DNS, TCP, host key and authentication without opening a terminal.
func (m *Manager) Test(ctx context.Context, hops []Hop) TestResult {
	res := TestResult{DNS: "failed", TCP: "skipped", HostKey: "skipped", Auth: "skipped"}
	if len(hops) == 0 {
		res.Error = Code(ErrBadTarget)
		return res
	}
	first := hops[0]
	if _, err := parseIP(first.Address); err != nil {
		ips, lerr := net.DefaultResolver.LookupHost(ctx, first.Address)
		if lerr != nil || len(ips) == 0 {
			res.Error = "dns_failed"
			return res
		}
	}
	res.DNS = "ok"
	start := time.Now()
	pr := &probe{}
	chain, err := Dial(ctx, hops, m.Policy, pr, 10*time.Second)
	res.LatencyMS = time.Since(start).Milliseconds()
	res.Fingerprint, res.KeyType = pr.fp, pr.kt
	if err == nil {
		chain.Close()
		res.TCP, res.HostKey, res.Auth = "ok", "known", "ok"
		return res
	}
	res.Error = Code(err)
	switch {
	case errors.Is(err, ErrBadTarget):
		res.DNS = "ok"
	case errors.Is(err, ErrHostKeyChanged):
		res.TCP, res.HostKey = "ok", "changed"
	case errors.Is(err, ErrHostKeyRejected) && pr.state == "unknown":
		res.TCP, res.HostKey = "ok", "unknown"
	case errors.Is(err, ErrAuthFailed):
		res.TCP, res.HostKey, res.Auth = "ok", "known", "failed"
	default:
		res.TCP = "failed"
	}
	return res
}

func parseIP(s string) (net.IP, error) {
	if ip := net.ParseIP(s); ip != nil {
		return ip, nil
	}
	return nil, errors.New("not an ip")
}

// quiet refuses every host key prompt: batch operations only run against hosts whose key is already trusted.
type quiet struct{}

func (quiet) HostKey(context.Context, int, string, string) (bool, error) { return false, nil }
func (quiet) Interactive(context.Context, string, string, []string, []bool) ([]string, error) {
	return nil, ErrAuthFailed
}
func (quiet) Changed(int, string, string) {}

// ExecResult is one host's output from a batch run.
type ExecResult struct {
	Output    string
	ExitCode  int
	Error     string
	Truncated bool
}

const maxExecOutput = 256 << 10

type capped struct {
	mu  sync.Mutex
	buf bytes.Buffer
	cut bool
	// tee receives each chunk as it arrives (live streaming); nil = off.
	tee func(string)
}

func (c *capped) snapshot() (string, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.buf.String(), c.cut
}

func (c *capped) Write(p []byte) (int, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.buf.Len()+len(p) > maxExecOutput {
		c.cut = true
		p = p[:max(0, maxExecOutput-c.buf.Len())]
	}
	c.buf.Write(p)
	if c.tee != nil && len(p) > 0 {
		c.tee(string(p))
	}
	return len(p), nil
}

// Exec runs one command on the target of a chain and returns its (capped) combined output. stdin is optional.
func (m *Manager) Exec(ctx context.Context, hops []Hop, command string, stdin string, timeout time.Duration) ExecResult {
	return m.ExecStream(ctx, hops, command, stdin, timeout, nil)
}

// ExecStream is Exec that also reports output chunks as they arrive (SSH-61).
func (m *Manager) ExecStream(ctx context.Context, hops []Hop, command string, stdin string, timeout time.Duration, onChunk func(string)) ExecResult {
	if timeout <= 0 {
		timeout = 60 * time.Second
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	chain, err := Dial(ctx, hops, m.Policy, quiet{}, 10*time.Second)
	if err != nil {
		return ExecResult{Error: Code(err), ExitCode: -1}
	}
	defer chain.Close()
	sess, err := chain.Target().NewSession()
	if err != nil {
		return ExecResult{Error: "connect_failed", ExitCode: -1}
	}
	defer func() { _ = sess.Close() }()
	out := &capped{tee: onChunk}
	sess.Stdout, sess.Stderr = out, out
	if stdin != "" {
		sess.Stdin = strings.NewReader(stdin)
	}
	done := make(chan error, 1)
	go func() { done <- sess.Run(command) }()
	select {
	case err = <-done:
	case <-ctx.Done():
		_ = sess.Close()
		s, cut := out.snapshot()
		return ExecResult{Output: s, ExitCode: -1, Error: "timeout", Truncated: cut}
	}
	s, cut := out.snapshot()
	res := ExecResult{Output: s, Truncated: cut}
	var ee *ssh.ExitError
	switch {
	case err == nil:
	case errors.As(err, &ee):
		res.ExitCode = ee.ExitStatus()
	default:
		res.ExitCode, res.Error = -1, "connect_failed"
	}
	return res
}

// installScript appends the key read from stdin to authorized_keys, creating ~/.ssh with safe permissions and
// skipping duplicates (SSH-13). The key never appears in the command line.
const installScript = `umask 077; IFS= read -r KEY || exit 2; [ -n "$KEY" ] || exit 2; ` +
	`mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh" && touch "$HOME/.ssh/authorized_keys" && chmod 600 "$HOME/.ssh/authorized_keys" && ` +
	`if grep -qxF -- "$KEY" "$HOME/.ssh/authorized_keys"; then echo exists; else printf '%s\n' "$KEY" >> "$HOME/.ssh/authorized_keys" && echo added; fi`

// InstallKey adds a public key to the target's authorized_keys. Returns "added" or "exists".
func (m *Manager) InstallKey(ctx context.Context, hops []Hop, publicKey string) (string, error) {
	pub, _, _, _, err := ssh.ParseAuthorizedKey([]byte(publicKey))
	if err != nil {
		return "", fmt.Errorf("invalid public key")
	}
	line := strings.TrimSpace(string(ssh.MarshalAuthorizedKey(pub)))
	r := m.Exec(ctx, hops, installScript, line+"\n", 30*time.Second)
	if r.Error != "" {
		return "", errors.New(r.Error)
	}
	if r.ExitCode != 0 {
		return "", errors.New("install_failed")
	}
	if strings.Contains(r.Output, "exists") {
		return "exists", nil
	}
	return "added", nil
}
