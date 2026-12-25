package sftpx

import (
	"context"
	"encoding/binary"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx/sshtest"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

type fwdWorld struct {
	f    *Forwards
	srv  *sshtest.Server
	hops []sshx.Hop
}

func newFwd(t *testing.T) *fwdWorld {
	t.Helper()
	st, err := store.Open(context.Background(), t.TempDir()+"/f.db")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	env, _ := crypto.NewEnvelope(make([]byte, 32))
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	mgr := sshx.NewManager(log)
	mgr.Policy = sshx.DialPolicy{AllowLoopback: true}
	srv := sshtest.StartT(t, "pw")
	f := NewForwards(st.DB, env, mgr, log)
	ctx, cancel := context.WithCancel(context.Background())
	f.root = ctx
	t.Cleanup(func() { cancel(); f.StopAll(); f.Wait() })
	return &fwdWorld{f: f, srv: srv, hops: []sshx.Hop{{Address: srv.Host, Port: srv.Port, User: "alice", Auth: sshx.Auth{Password: "pw"}, KnownFingerprints: []string{srv.Fingerprint()}}}}
}

func echoServer(t *testing.T, prefix string) string {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = ln.Close() })
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go func() {
				defer func() { _ = c.Close() }()
				buf := make([]byte, 64)
				n, _ := c.Read(buf)
				_, _ = c.Write([]byte(prefix + string(buf[:n])))
			}()
		}
	}()
	return ln.Addr().String()
}

func roundTrip(t *testing.T, addr, msg string) string {
	t.Helper()
	var c net.Conn
	var err error
	for i := 0; i < 50; i++ {
		if c, err = net.DialTimeout("tcp", addr, time.Second); err == nil {
			break
		}
		time.Sleep(50 * time.Millisecond)
	}
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = c.Close() }()
	_ = c.SetDeadline(time.Now().Add(5 * time.Second))
	_, _ = c.Write([]byte(msg))
	b, _ := io.ReadAll(c)
	return string(b)
}

func TestForwardValidation(t *testing.T) {
	ok := ForwardSpec{Type: "L", DestHost: "db.internal", DestPort: 5432}
	if ok.Validate() != nil {
		t.Fatal("valid")
	}
	for name, s := range map[string]ForwardSpec{
		"type":         {Type: "X", DestHost: "a", DestPort: 1},
		"no dest":      {Type: "L"},
		"bad port":     {Type: "L", DestHost: "a", DestPort: 70000},
		"host junk":    {Type: "L", DestHost: "a b", DestPort: 1},
		"http on R":    {Type: "R", DestHost: "a", DestPort: 1, BindPort: 9, HTTP: true},
		"R needs bind": {Type: "R", DestHost: "a", DestPort: 1},
		"bind range":   {Type: "L", DestHost: "a", DestPort: 1, BindPort: -1},
	} {
		if s.Validate() == nil {
			t.Errorf("%s must be rejected", name)
		}
	}
}

func TestLocalForwardCarriesTraffic(t *testing.T) {
	w := newFwd(t)
	dest := echoServer(t, "echo:")
	host, port, _ := net.SplitHostPort(dest)
	var p int
	_, _ = fmt.Sscan(port, &p)
	spec, err := w.f.Save(context.Background(), ForwardSpec{HostID: "h", Type: "L", DestHost: host, DestPort: p}, w.hops)
	if err != nil {
		t.Fatal(err)
	}
	if err := w.f.Start(context.Background(), spec.ID); err != nil {
		t.Fatal(err)
	}
	list, _ := w.f.List(context.Background())
	if len(list) != 1 || list[0].State != "running" || !strings.HasPrefix(list[0].Listening, "127.0.0.1:") {
		t.Fatalf("status: %+v", list)
	}
	if got := roundTrip(t, list[0].Listening, "hi"); got != "echo:hi" {
		t.Fatalf("through the tunnel: %q", got)
	}
	w.f.Stop(spec.ID)
	if l, _ := w.f.List(context.Background()); l[0].State != "stopped" {
		t.Fatal("stopped")
	}
}

func TestSaveRequiresTrustedKeysAndSealsCredentials(t *testing.T) {
	w := newFwd(t)
	bad := []sshx.Hop{{Address: "x", Port: 22, User: "u", Auth: sshx.Auth{Password: "pw"}}}
	if _, err := w.f.Save(context.Background(), ForwardSpec{Type: "D"}, bad); err == nil {
		t.Fatal("unknown host key")
	}
	spec, err := w.f.Save(context.Background(), ForwardSpec{Type: "D", Label: "socks"}, w.hops)
	if err != nil {
		t.Fatal(err)
	}
	var enc []byte
	_ = w.f.DB.QueryRow(`SELECT enc_hops FROM forwards WHERE id=?`, spec.ID).Scan(&enc)
	if strings.Contains(string(enc), "pw") || strings.Contains(string(enc), w.srv.Host) {
		t.Fatal("credentials must be sealed")
	}
	if err := w.f.Delete(context.Background(), spec.ID); err != nil {
		t.Fatal(err)
	}
	if l, _ := w.f.List(context.Background()); len(l) != 0 {
		t.Fatal("deleted")
	}
}

func TestDynamicSocks5(t *testing.T) {
	w := newFwd(t)
	dest := echoServer(t, "socks:")
	spec, _ := w.f.Save(context.Background(), ForwardSpec{Type: "D"}, w.hops)
	if err := w.f.Start(context.Background(), spec.ID); err != nil {
		t.Fatal(err)
	}
	l, _ := w.f.List(context.Background())
	c, err := net.DialTimeout("tcp", l[0].Listening, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = c.Close() }()
	_ = c.SetDeadline(time.Now().Add(5 * time.Second))
	_, _ = c.Write([]byte{5, 1, 0})
	greet := make([]byte, 2)
	_, _ = io.ReadFull(c, greet)
	if greet[0] != 5 || greet[1] != 0 {
		t.Fatalf("greeting: %v", greet)
	}
	ap := net.TCPAddr{}
	host, port, _ := net.SplitHostPort(dest)
	ip := net.ParseIP(host).To4()
	var pn uint16
	_, _ = fmt.Sscan(port, &pn)
	_ = ap
	req := append([]byte{5, 1, 0, 1}, ip...)
	req = binary.BigEndian.AppendUint16(req, pn)
	_, _ = c.Write(req)
	rep := make([]byte, 10)
	if _, err := io.ReadFull(c, rep); err != nil || rep[1] != 0 {
		t.Fatalf("connect reply: %v %v", rep, err)
	}
	_, _ = c.Write([]byte("x"))
	b, _ := io.ReadAll(c)
	if string(b) != "socks:x" {
		t.Fatalf("socks payload: %q", b)
	}
	// Unsupported command (BIND) is refused politely.
	c2, _ := net.DialTimeout("tcp", l[0].Listening, 2*time.Second)
	defer func() { _ = c2.Close() }()
	_, _ = c2.Write([]byte{5, 1, 0})
	_, _ = io.ReadFull(c2, make([]byte, 2))
	_, _ = c2.Write([]byte{5, 2, 0, 1, 1, 2, 3, 4, 0, 80})
	rr := make([]byte, 10)
	_, _ = io.ReadFull(c2, rr)
	if rr[1] != 7 {
		t.Fatalf("command not supported: %v", rr)
	}
}

func TestRemoteForwardReachesGatewaySideService(t *testing.T) {
	w := newFwd(t)
	dest := echoServer(t, "gateway-side:")
	host, port, _ := net.SplitHostPort(dest)
	var p int
	_, _ = fmt.Sscan(port, &p)
	// The remote server opens a free port; the test server honours the requested bind port 0 only when non-zero is
	// not required, so pick a free one first.
	free, _ := net.Listen("tcp", "127.0.0.1:0")
	bind := free.Addr().(*net.TCPAddr).Port
	_ = free.Close()
	spec, err := w.f.Save(context.Background(), ForwardSpec{Type: "R", BindPort: bind, DestHost: host, DestPort: p}, w.hops)
	if err != nil {
		t.Fatal(err)
	}
	if err := w.f.Start(context.Background(), spec.ID); err != nil {
		t.Fatal(err)
	}
	if got := roundTrip(t, fmt.Sprintf("127.0.0.1:%d", bind), "ping"); got != "gateway-side:ping" {
		t.Fatalf("remote forward: %q", got)
	}
}

func TestHTTPExposureProxiesOnlyThatForward(t *testing.T) {
	w := newFwd(t)
	app := httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		http.SetCookie(rw, &http.Cookie{Name: "sid", Value: "1", Path: "/", Domain: "evil.example"})
		_, _ = rw.Write([]byte("admin panel: " + r.URL.Path + " auth=" + r.Header.Get("Authorization") + " jwt=" + r.Header.Get("Cf-Access-Jwt-Assertion") + " cookie=" + r.Header.Get("Cookie")))
	}))
	defer app.Close()
	host, port, _ := net.SplitHostPort(strings.TrimPrefix(app.URL, "http://"))
	var p int
	_, _ = fmt.Sscan(port, &p)
	spec, _ := w.f.Save(context.Background(), ForwardSpec{Type: "L", DestHost: host, DestPort: p, HTTP: true}, w.hops)
	other, _ := w.f.Save(context.Background(), ForwardSpec{Type: "L", DestHost: host, DestPort: p, HTTP: false}, w.hops)
	_ = w.f.Start(context.Background(), spec.ID)
	_ = w.f.Start(context.Background(), other.ID)
	h := w.f.HTTPProxy()
	get := func(path string, hdr map[string]string) *httptest.ResponseRecorder {
		req := httptest.NewRequest("GET", path, nil)
		for k, v := range hdr {
			req.Header.Set(k, v)
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		return rec
	}
	var rec *httptest.ResponseRecorder
	for i := 0; i < 30; i++ {
		rec = get("/fwd/"+spec.ID+"/admin/x", map[string]string{"Authorization": "Bearer secret", "Cf-Access-Jwt-Assertion": "jwt-secret", "Cookie": "nx_rt=refresh"})
		if rec.Code == 200 {
			break
		}
		time.Sleep(50 * time.Millisecond)
	}
	body := rec.Body.String()
	if rec.Code != 200 || !strings.Contains(body, "admin panel: /admin/x") {
		t.Fatalf("proxy: %d %q", rec.Code, body)
	}
	if strings.Contains(body, "secret") || strings.Contains(body, "refresh") {
		t.Fatalf("gateway credentials must never reach the forwarded service: %q", body)
	}
	ck := rec.Header().Get("Set-Cookie")
	if !strings.Contains(ck, "Path=/fwd/"+spec.ID+"/") || strings.Contains(ck, "evil.example") {
		t.Fatalf("cookie must be confined to the forward: %q", ck)
	}
	if rec.Header().Get("X-Frame-Options") != "DENY" {
		t.Fatal("framing")
	}
	if get("/fwd/"+other.ID+"/", nil).Code != 404 {
		t.Fatal("forwards not exposed over HTTP are unreachable")
	}
	if get("/fwd/unknown/", nil).Code != 404 {
		t.Fatal("unknown id")
	}
	if r := get("/fwd/"+spec.ID, nil); r.Code != 302 {
		t.Fatalf("redirect to trailing slash: %d", r.Code)
	}
}

func TestAutoStartOnBoot(t *testing.T) {
	w := newFwd(t)
	dest := echoServer(t, "x:")
	host, port, _ := net.SplitHostPort(dest)
	var p int
	_, _ = fmt.Sscan(port, &p)
	_, _ = w.f.Save(context.Background(), ForwardSpec{Type: "L", DestHost: host, DestPort: p, AutoStart: true}, w.hops)
	_, _ = w.f.Save(context.Background(), ForwardSpec{Type: "L", DestHost: host, DestPort: p, AutoStart: false}, w.hops)
	ctx, cancel := context.WithCancel(context.Background())
	w.f.StartAuto(ctx)
	l, _ := w.f.List(ctx)
	running := 0
	for _, s := range l {
		if s.State == "running" {
			running++
		}
	}
	if running != 1 {
		t.Fatalf("exactly the auto-start rule runs: %+v", l)
	}
	cancel()
}
