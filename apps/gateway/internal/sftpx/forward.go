package sftpx

import (
	"context"
	"database/sql"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx"
)

// ForwardSpec describes a port forward (SSH-50). Local and dynamic listeners bind to the gateway's loopback only.
type ForwardSpec struct {
	ID        string `json:"id"`
	HostID    string `json:"hostId"`
	Label     string `json:"label"`
	Type      string `json:"type"` // L | R | D
	BindPort  int    `json:"bindPort"`
	DestHost  string `json:"destHost"`
	DestPort  int    `json:"destPort"`
	AutoStart bool   `json:"autoStart"`
	// HTTP exposes a local forward at /fwd/<id>/ behind Cloudflare Access (SSH-51).
	HTTP bool `json:"http"`
}

// ForwardStatus adds runtime state.
type ForwardStatus struct {
	ForwardSpec
	State     string `json:"state"` // stopped | running | error
	Error     string `json:"error,omitempty"`
	Active    int    `json:"activeConns"`
	Listening string `json:"listening,omitempty"`
}

// ErrBadForward is returned for invalid specs.
var ErrBadForward = errors.New("sftpx: invalid forward")

type fwdRun struct {
	spec   ForwardSpec
	hops   []sshx.Hop
	cancel context.CancelFunc
	ln     net.Listener
	state  string
	err    string
	active int
	mu     sync.Mutex
	chain  *sshx.Chain
}

// Forwards manages tunnels, persisted so auto-start rules survive restarts.
type Forwards struct {
	DB  *sql.DB
	Env *crypto.Envelope
	SSH *sshx.Manager
	Log *slog.Logger

	mu   sync.Mutex
	runs map[string]*fwdRun
	root context.Context
	wg   sync.WaitGroup
}

// NewForwards creates the manager.
func NewForwards(db *sql.DB, env *crypto.Envelope, ssh *sshx.Manager, log *slog.Logger) *Forwards {
	return &Forwards{DB: db, Env: env, SSH: ssh, Log: log, runs: map[string]*fwdRun{}, root: context.Background()}
}

// Validate checks a spec.
func (f *ForwardSpec) Validate() error {
	if f.Type != "L" && f.Type != "R" && f.Type != "D" {
		return ErrBadForward
	}
	if f.BindPort < 0 || f.BindPort > 65535 {
		return ErrBadForward
	}
	if f.Type != "D" && (f.DestHost == "" || f.DestPort < 1 || f.DestPort > 65535 || len(f.DestHost) > 253 || strings.ContainsAny(f.DestHost, " \t\r\n/")) {
		return ErrBadForward
	}
	if f.HTTP && f.Type != "L" {
		return ErrBadForward // only local forwards can be exposed over HTTP
	}
	if f.Type == "R" && f.BindPort == 0 {
		return ErrBadForward
	}
	return nil
}

// Save stores a forward with its sealed credentials.
func (f *Forwards) Save(ctx context.Context, spec ForwardSpec, hops []sshx.Hop) (ForwardSpec, error) {
	if err := spec.Validate(); err != nil {
		return spec, err
	}
	for _, h := range hops {
		if len(h.KnownFingerprints) == 0 {
			return spec, errors.New("sftpx: every hop needs a trusted host key")
		}
	}
	if spec.ID == "" {
		spec.ID = uuid.NewString()
	}
	hb, _ := json.Marshal(hops) // #nosec G117 -- sealed with the server KEK below
	enc, err := f.Env.Seal(hb, []byte("fwd:"+spec.ID))
	if err != nil {
		return spec, err
	}
	sb, _ := json.Marshal(spec)
	_, err = f.DB.ExecContext(ctx, `INSERT INTO forwards(id,data,enc_hops,created_at) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data, enc_hops=excluded.enc_hops`, spec.ID, string(sb), enc, time.Now().Unix())
	return spec, err
}

// Delete stops and removes a forward.
func (f *Forwards) Delete(ctx context.Context, id string) error {
	f.Stop(id)
	_, err := f.DB.ExecContext(ctx, `DELETE FROM forwards WHERE id=?`, id)
	return err
}

func (f *Forwards) load(ctx context.Context, id string) (ForwardSpec, []sshx.Hop, error) {
	var d string
	var enc []byte
	if err := f.DB.QueryRowContext(ctx, `SELECT data, enc_hops FROM forwards WHERE id=?`, id).Scan(&d, &enc); err != nil {
		return ForwardSpec{}, nil, err
	}
	var spec ForwardSpec
	if err := json.Unmarshal([]byte(d), &spec); err != nil {
		return spec, nil, err
	}
	plain, err := f.Env.Open(enc, []byte("fwd:"+id))
	if err != nil {
		return spec, nil, err
	}
	var hops []sshx.Hop
	if err := json.Unmarshal(plain, &hops); err != nil {
		return spec, nil, err
	}
	return spec, hops, nil
}

// List returns every forward with its state.
func (f *Forwards) List(ctx context.Context) ([]ForwardStatus, error) {
	rows, err := f.DB.QueryContext(ctx, `SELECT data FROM forwards ORDER BY created_at`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []ForwardStatus{}
	for rows.Next() {
		var d string
		var s ForwardSpec
		if rows.Scan(&d) != nil || json.Unmarshal([]byte(d), &s) != nil {
			continue
		}
		st := ForwardStatus{ForwardSpec: s, State: "stopped"}
		f.mu.Lock()
		if r := f.runs[s.ID]; r != nil {
			r.mu.Lock()
			st.State, st.Error, st.Active = r.state, r.err, r.active
			if r.ln != nil {
				st.Listening = r.ln.Addr().String()
			}
			r.mu.Unlock()
		}
		f.mu.Unlock()
		out = append(out, st)
	}
	return out, rows.Err()
}

// Start opens the tunnel (SSH-52: status active, stop button).
func (f *Forwards) Start(ctx context.Context, id string) error {
	spec, hops, err := f.load(ctx, id)
	if err != nil {
		return err
	}
	f.Stop(id)
	chain, err := sshx.Dial(ctx, hops, f.SSH.Policy, quietPrompter{}, 15*time.Second)
	if err != nil {
		return err
	}
	rctx, cancel := context.WithCancel(f.root)
	r := &fwdRun{spec: spec, hops: hops, cancel: cancel, chain: chain, state: "running"}
	var ln net.Listener
	switch spec.Type {
	case "L", "D":
		ln, err = net.Listen("tcp", net.JoinHostPort("127.0.0.1", strconv.Itoa(spec.BindPort)))
	case "R":
		ln, err = chain.Target().Listen("tcp", net.JoinHostPort("127.0.0.1", strconv.Itoa(spec.BindPort)))
	}
	if err != nil {
		cancel()
		chain.Close()
		return err
	}
	r.ln = ln
	f.mu.Lock()
	f.runs[id] = r
	f.mu.Unlock()
	f.wg.Add(1)
	go func() {
		defer f.wg.Done()
		f.serve(rctx, r)
	}()
	return nil
}

type quietPrompter struct{}

func (quietPrompter) HostKey(context.Context, int, string, string) (bool, error) { return false, nil }
func (quietPrompter) Interactive(context.Context, string, string, []string, []bool) ([]string, error) {
	return nil, sshx.ErrAuthFailed
}
func (quietPrompter) Changed(int, string, string) {}

// Stop closes a tunnel.
func (f *Forwards) Stop(id string) {
	f.mu.Lock()
	r := f.runs[id]
	delete(f.runs, id)
	f.mu.Unlock()
	if r != nil {
		r.cancel()
		_ = r.ln.Close()
		r.chain.Close()
	}
}

// StartAuto starts every auto-start forward and binds the manager's lifetime to ctx.
func (f *Forwards) StartAuto(ctx context.Context) {
	f.root = ctx
	list, err := f.List(ctx)
	if err != nil {
		return
	}
	for _, s := range list {
		if s.AutoStart {
			if err := f.Start(ctx, s.ID); err != nil {
				f.Log.Warn("auto-start forward failed", "id", s.ID)
			}
		}
	}
	go func() {
		<-ctx.Done()
		f.StopAll()
	}()
}

// StopAll closes every tunnel.
func (f *Forwards) StopAll() {
	f.mu.Lock()
	ids := make([]string, 0, len(f.runs))
	for id := range f.runs {
		ids = append(ids, id)
	}
	f.mu.Unlock()
	for _, id := range ids {
		f.Stop(id)
	}
}

// Wait blocks until all listeners ended (tests).
func (f *Forwards) Wait() { f.wg.Wait() }

func (f *Forwards) serve(ctx context.Context, r *fwdRun) {
	for {
		c, err := r.ln.Accept()
		if err != nil {
			if ctx.Err() == nil {
				r.mu.Lock()
				r.state, r.err = "error", "listener_closed"
				r.mu.Unlock()
			}
			return
		}
		go func() {
			r.mu.Lock()
			r.active++
			r.mu.Unlock()
			defer func() {
				r.mu.Lock()
				r.active--
				r.mu.Unlock()
				_ = c.Close()
			}()
			switch r.spec.Type {
			case "L":
				up, err := r.chain.Target().Dial("tcp", net.JoinHostPort(r.spec.DestHost, strconv.Itoa(r.spec.DestPort)))
				if err == nil {
					bridge(c, up)
				}
			case "R":
				// Remote forward: the connection arrives from the server; connect it to the destination
				// from the gateway, which must be an address the dial policy allows.
				dst := net.JoinHostPort(r.spec.DestHost, strconv.Itoa(r.spec.DestPort))
				d := net.Dialer{Timeout: 10 * time.Second, Control: f.SSH.Policy.Control}
				if up, err := d.DialContext(ctx, "tcp", dst); err == nil {
					bridge(c, up)
				}
			case "D":
				f.socks(ctx, r, c)
			}
		}()
	}
}

func bridge(a, b net.Conn) {
	done := make(chan struct{}, 2)
	cp := func(dst, src net.Conn) {
		_, _ = io.Copy(dst, src)
		if cw, ok := dst.(interface{ CloseWrite() error }); ok {
			_ = cw.CloseWrite()
		}
		done <- struct{}{}
	}
	go cp(a, b)
	go cp(b, a)
	<-done
	<-done
	_ = a.Close()
	_ = b.Close()
}

// socks implements the SOCKS5 CONNECT command without authentication (listener is loopback-only).
func (f *Forwards) socks(_ context.Context, r *fwdRun, c net.Conn) {
	_ = c.SetDeadline(time.Now().Add(15 * time.Second))
	hdr := make([]byte, 2)
	if _, err := io.ReadFull(c, hdr); err != nil || hdr[0] != 5 {
		return
	}
	if _, err := io.CopyN(io.Discard, c, int64(hdr[1])); err != nil {
		return
	}
	_, _ = c.Write([]byte{5, 0})
	req := make([]byte, 4)
	if _, err := io.ReadFull(c, req); err != nil || req[0] != 5 || req[1] != 1 {
		_, _ = c.Write([]byte{5, 7, 0, 1, 0, 0, 0, 0, 0, 0})
		return
	}
	var host string
	switch req[3] {
	case 1:
		b := make([]byte, 4)
		if _, err := io.ReadFull(c, b); err != nil {
			return
		}
		host = net.IP(b).String()
	case 3:
		l := make([]byte, 1)
		if _, err := io.ReadFull(c, l); err != nil {
			return
		}
		b := make([]byte, l[0])
		if _, err := io.ReadFull(c, b); err != nil {
			return
		}
		host = string(b)
	case 4:
		b := make([]byte, 16)
		if _, err := io.ReadFull(c, b); err != nil {
			return
		}
		host = net.IP(b).String()
	default:
		return
	}
	pb := make([]byte, 2)
	if _, err := io.ReadFull(c, pb); err != nil {
		return
	}
	up, err := r.chain.Target().Dial("tcp", net.JoinHostPort(host, strconv.Itoa(int(binary.BigEndian.Uint16(pb)))))
	if err != nil {
		_, _ = c.Write([]byte{5, 5, 0, 1, 0, 0, 0, 0, 0, 0})
		return
	}
	_, _ = c.Write([]byte{5, 0, 0, 1, 0, 0, 0, 0, 0, 0})
	_ = c.SetDeadline(time.Time{})
	bridge(c, up)
}

// HTTPProxy serves /fwd/<id>/... by reverse-proxying to a running local forward (SSH-51). Cloudflare Access and the
// gateway's Access gate protect it; it only ever connects to that forward's own loopback port.
func (f *Forwards) HTTPProxy() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rest := strings.TrimPrefix(r.URL.Path, "/fwd/")
		id, sub, _ := strings.Cut(rest, "/")
		f.mu.Lock()
		run := f.runs[id]
		f.mu.Unlock()
		if run == nil || !run.spec.HTTP || run.spec.Type != "L" || run.ln == nil {
			http.NotFound(w, r)
			return
		}
		target := &url.URL{Scheme: "http", Host: run.ln.Addr().String()}
		prefix := "/fwd/" + id
		rp := &httputil.ReverseProxy{
			Rewrite: func(pr *httputil.ProxyRequest) {
				pr.SetURL(target)
				pr.Out.URL.Path = "/" + sub
				pr.Out.URL.RawPath = ""
				pr.Out.Host = target.Host
				pr.Out.Header.Del("Cf-Access-Jwt-Assertion") // the forwarded service must not receive our Access token
				pr.Out.Header.Del("Authorization")
				pr.Out.Header.Del("Cookie")
			},
			ModifyResponse: func(resp *http.Response) error {
				cookies := resp.Header.Values("Set-Cookie")
				resp.Header.Del("Set-Cookie")
				for _, c := range cookies { // keep cookies inside this forward's path, never the gateway's
					parts := strings.Split(c, ";")
					kept := []string{parts[0]}
					for _, p := range parts[1:] {
						k := strings.ToLower(strings.TrimSpace(p))
						if strings.HasPrefix(k, "path=") || strings.HasPrefix(k, "domain=") {
							continue
						}
						kept = append(kept, p)
					}
					kept = append(kept, " Path="+prefix+"/")
					resp.Header.Add("Set-Cookie", strings.Join(kept, ";"))
				}
				resp.Header.Set("X-Frame-Options", "DENY")
				resp.Header.Set("Content-Security-Policy", "frame-ancestors 'none'")
				resp.Header.Set("Cache-Control", "no-store")
				return nil
			},
			ErrorHandler: func(w http.ResponseWriter, _ *http.Request, _ error) {
				http.Error(w, "forward unavailable", http.StatusBadGateway)
			},
		}
		if sub == "" && !strings.HasSuffix(r.URL.Path, "/") {
			http.Redirect(w, r, prefix+"/", http.StatusFound) // #nosec G710 -- prefix is "/fwd/" plus an id that matched a known forward
			return
		}
		rp.ServeHTTP(w, r)
	})
}

var _ = fmt.Sprintf
