package sshx

import (
	"context"
	"os"
	"path/filepath"

	"errors"
	"golang.org/x/crypto/ssh"
	"io"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/objstore"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx/sshtest"
)

type prompt struct {
	mu      sync.Mutex
	accept  bool
	asked   []string
	changed []string
	otp     string
}

func (p *prompt) HostKey(_ context.Context, _ int, fp, _ string) (bool, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.asked = append(p.asked, fp)
	return p.accept, nil
}
func (p *prompt) Interactive(context.Context, string, string, []string, []bool) ([]string, error) {
	return []string{p.otp}, nil
}
func (p *prompt) Changed(_ int, fp, _ string) {
	p.mu.Lock()
	p.changed = append(p.changed, fp)
	p.mu.Unlock()
}

func newMgr() *Manager {
	m := NewManager(slog.New(slog.NewTextHandler(io.Discard, nil)))
	m.Policy = DialPolicy{AllowLoopback: true}
	return m
}

func hopFor(s *sshtest.Server, a Auth, known ...string) Hop {
	return Hop{Address: s.Host, Port: s.Port, User: "alice", Auth: a, KnownFingerprints: known}
}

// readUntil collects attachment output until it contains want.
func readUntil(t *testing.T, a *Attachment, want string) string {
	t.Helper()
	var sb strings.Builder
	timeout := time.After(5 * time.Second)
	for {
		select {
		case b := <-a.C:
			sb.Write(b)
			if strings.Contains(sb.String(), want) {
				return sb.String()
			}
		case <-timeout:
			t.Fatalf("timeout waiting for %q; got %q", want, sb.String())
		}
	}
}

func TestPasswordSessionEchoAndExit(t *testing.T) {
	srv := sshtest.StartT(t, "pw")
	m := newMgr()
	pr := &prompt{accept: true}
	s, err := m.Connect(context.Background(), []Hop{hopFor(srv, Auth{Password: "pw"})}, SessionParams{HostID: "h1", Label: "box"}, pr)
	if err != nil {
		t.Fatal(err)
	}
	if len(pr.asked) != 1 || pr.asked[0] != srv.Fingerprint() {
		t.Fatalf("TOFU prompt: %v", pr.asked)
	}
	a, _ := s.Attach(0)
	readUntil(t, a, "welcome alice")
	_ = s.Write([]byte("hello\n"))
	readUntil(t, a, "echo:hello")
	_ = s.Write([]byte("exit\n"))
	select {
	case <-s.Done():
	case <-time.After(5 * time.Second):
		t.Fatal("session did not end")
	}
	if e := s.Exit(); e == nil || e.Code != 3 {
		t.Fatalf("exit: %+v", e)
	}
}

func TestKeyAndPassphraseAndBoth(t *testing.T) {
	pemKey, pub := sshtest.NewKey("")
	pemEnc, pubEnc := sshtest.NewKey("s3cret")
	pr := &prompt{accept: true}
	for name, tc := range map[string]struct {
		srv  *sshtest.Server
		auth Auth
		want string
	}{
		"key":        {sshtest.StartT(t, "", pub), Auth{PrivateKey: pemKey}, "key"},
		"passphrase": {sshtest.StartT(t, "", pubEnc), Auth{PrivateKey: pemEnc, Passphrase: "s3cret"}, "key"},
	} {
		t.Run(name, func(t *testing.T) {
			c, err := Dial(context.Background(), []Hop{hopFor(tc.srv, tc.auth)}, DialPolicy{AllowLoopback: true}, pr, 0)
			if err != nil {
				t.Fatal(err)
			}
			defer c.Close()
			if c.Method != tc.want {
				t.Fatalf("method %q", c.Method)
			}
		})
	}
	t.Run("wrong passphrase", func(t *testing.T) {
		srv := sshtest.StartT(t, "", pubEnc)
		_, err := Dial(context.Background(), []Hop{hopFor(srv, Auth{PrivateKey: pemEnc, Passphrase: "nope"})}, DialPolicy{AllowLoopback: true}, pr, 0)
		if !errors.Is(err, ErrAuthFailed) {
			t.Fatalf("got %v", err)
		}
	})
	t.Run("password plus key", func(t *testing.T) {
		srv := sshtest.StartT(t, "pw", pub)
		srv.SetRequireBoth(true)
		c, err := Dial(context.Background(), []Hop{hopFor(srv, Auth{PrivateKey: pemKey, Password: "pw"})}, DialPolicy{AllowLoopback: true}, pr, 0)
		if err != nil {
			t.Fatal(err)
		}
		c.Close()
		if _, err := Dial(context.Background(), []Hop{hopFor(srv, Auth{PrivateKey: pemKey, Password: "bad"})}, DialPolicy{AllowLoopback: true}, pr, 0); !errors.Is(err, ErrAuthFailed) {
			t.Fatalf("bad password: %v", err)
		}
	})
	t.Run("wrong password", func(t *testing.T) {
		srv := sshtest.StartT(t, "pw")
		if _, err := Dial(context.Background(), []Hop{hopFor(srv, Auth{Password: "x"})}, DialPolicy{AllowLoopback: true}, pr, 0); !errors.Is(err, ErrAuthFailed) {
			t.Fatalf("got %v", err)
		}
	})
	t.Run("no credentials", func(t *testing.T) {
		srv := sshtest.StartT(t, "pw")
		if _, err := Dial(context.Background(), []Hop{hopFor(srv, Auth{})}, DialPolicy{AllowLoopback: true}, pr, 0); !errors.Is(err, ErrAuthFailed) {
			t.Fatalf("got %v", err)
		}
	})
}

func TestKeyboardInteractive(t *testing.T) {
	srv := sshtest.StartT(t, "")
	srv.SetInteractive("123456")
	pr := &prompt{accept: true, otp: "123456"}
	c, err := Dial(context.Background(), []Hop{hopFor(srv, Auth{Interactive: true})}, DialPolicy{AllowLoopback: true}, pr, 0)
	if err != nil {
		t.Fatal(err)
	}
	c.Close()
	pr.otp = "000000"
	if _, err := Dial(context.Background(), []Hop{hopFor(srv, Auth{Interactive: true})}, DialPolicy{AllowLoopback: true}, pr, 0); !errors.Is(err, ErrAuthFailed) {
		t.Fatalf("wrong otp: %v", err)
	}
}

func TestHostKeyPolicy(t *testing.T) {
	srv := sshtest.StartT(t, "pw")
	auth := Auth{Password: "pw"}
	pol := DialPolicy{AllowLoopback: true}

	t.Run("unknown and rejected", func(t *testing.T) {
		pr := &prompt{accept: false}
		if _, err := Dial(context.Background(), []Hop{hopFor(srv, auth)}, pol, pr, 0); !errors.Is(err, ErrHostKeyRejected) {
			t.Fatalf("got %v", err)
		}
	})
	t.Run("known fingerprint connects without prompting", func(t *testing.T) {
		pr := &prompt{}
		c, err := Dial(context.Background(), []Hop{hopFor(srv, auth, srv.Fingerprint())}, pol, pr, 0)
		if err != nil {
			t.Fatal(err)
		}
		c.Close()
		if len(pr.asked) != 0 {
			t.Fatal("must not prompt for a known key")
		}
	})
	t.Run("changed key is blocked and never offered for acceptance", func(t *testing.T) {
		pr := &prompt{accept: true}
		old := srv.Fingerprint()
		srv.RotateHostKey()
		_, err := Dial(context.Background(), []Hop{hopFor(srv, auth, old)}, pol, pr, 0)
		if !errors.Is(err, ErrHostKeyChanged) {
			t.Fatalf("got %v", err)
		}
		if len(pr.asked) != 0 || len(pr.changed) != 1 {
			t.Fatalf("asked=%v changed=%v", pr.asked, pr.changed)
		}
	})
	t.Run("no prompter means unknown keys are refused", func(t *testing.T) {
		if _, err := Dial(context.Background(), []Hop{hopFor(srv, auth)}, pol, nil, 0); !errors.Is(err, ErrHostKeyRejected) {
			t.Fatalf("got %v", err)
		}
	})
}

func TestJumpChain(t *testing.T) {
	jump := sshtest.StartT(t, "jpw")
	target := sshtest.StartT(t, "tpw")
	pr := &prompt{accept: true}
	hops := []Hop{hopFor(jump, Auth{Password: "jpw"}), hopFor(target, Auth{Password: "tpw"})}
	hops[1].User = "bob"
	m := newMgr()
	s, err := m.Connect(context.Background(), hops, SessionParams{}, pr)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	a, _ := s.Attach(0)
	readUntil(t, a, "welcome bob") // the shell belongs to the target, not the jump host
	if len(pr.asked) != 2 {
		t.Fatalf("each hop is verified: %v", pr.asked)
	}
	if _, err := Dial(context.Background(), make([]Hop, MaxHops+1), DialPolicy{}, pr, 0); !errors.Is(err, ErrTooManyHops) {
		t.Fatalf("hop cap: %v", err)
	}
}

func TestDialPolicyBlocksLoopbackAndMetadata(t *testing.T) {
	srv := sshtest.StartT(t, "pw")
	pr := &prompt{accept: true}
	if _, err := Dial(context.Background(), []Hop{hopFor(srv, Auth{Password: "pw"})}, DialPolicy{}, pr, 0); !errors.Is(err, ErrBadTarget) {
		t.Fatalf("loopback: %v", err)
	}
	h := Hop{Address: "169.254.169.254", Port: 22, User: "x", Auth: Auth{Password: "x"}}
	if _, err := Dial(context.Background(), []Hop{h}, DialPolicy{AllowLoopback: true}, pr, time.Second); !errors.Is(err, ErrBadTarget) {
		t.Fatalf("metadata: %v", err)
	}
}

func TestResumeReplaysOnlyMissingOutputAndSurvivesDetach(t *testing.T) {
	srv := sshtest.StartT(t, "pw")
	m := newMgr()
	s, err := m.Connect(context.Background(), []Hop{hopFor(srv, Auth{Password: "pw"})}, SessionParams{}, &prompt{accept: true})
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	a1, _ := s.Attach(0)
	first := readUntil(t, a1, "$ ")
	seq := uint64(len(first))
	s.Detach(a1)
	if s.Attached() {
		t.Fatal("still attached")
	}
	_ = s.Write([]byte("while-away\n")) // output produced while no browser is attached
	time.Sleep(300 * time.Millisecond)
	a2, _ := s.Attach(seq)
	got := readUntil(t, a2, "echo:while-away")
	if strings.Contains(got, "welcome") {
		t.Fatalf("replay must start at lastSeq, got %q", got)
	}
	if a2.Truncated {
		t.Fatal("not truncated")
	}
	// A newer attachment replaces the older one.
	a3, _ := s.Attach(s.Seq())
	select {
	case <-a2.Done():
	case <-time.After(time.Second):
		t.Fatal("old attachment must be closed")
	}
	_ = a3
}

func TestResumeFlagsTruncation(t *testing.T) {
	srv := sshtest.StartT(t, "pw")
	m := newMgr()
	s, err := m.Connect(context.Background(), []Hop{hopFor(srv, Auth{Password: "pw"})}, SessionParams{}, &prompt{accept: true})
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	s.mu.Lock()
	s.ring = make([]byte, BufferBytes)
	s.total = BufferBytes * 3
	s.mu.Unlock()
	a, _ := s.Attach(10)
	if !a.Truncated {
		t.Fatal("expected truncated replay")
	}
	if got := len(<-a.C); got != BufferBytes {
		t.Fatalf("replay %d", got)
	}
}

func TestTickets(t *testing.T) {
	m := newMgr()
	tk, _ := m.IssueTicket("sess-1")
	if id, ok := m.RedeemTicket(tk); !ok || id != "sess-1" {
		t.Fatal("redeem")
	}
	if _, ok := m.RedeemTicket(tk); ok {
		t.Fatal("tickets are single use")
	}
	if _, ok := m.RedeemTicket("bogus"); ok {
		t.Fatal("unknown ticket")
	}
	tk, _ = m.IssueTicket("sess-2")
	m.now = func() time.Time { return time.Now().Add(TicketTTL + time.Second) }
	if _, ok := m.RedeemTicket(tk); ok {
		t.Fatal("expired ticket")
	}
}

func TestLogAndRecording(t *testing.T) {
	srv := sshtest.StartT(t, "pw")
	m := newMgr()
	kek := make([]byte, 32)
	env, _ := crypto.NewEnvelope(kek)
	store := objstore.NewMemory()
	m.Recordings, m.Env = store, env
	var mu sync.Mutex
	var entries []LogEntry
	m.OnLog = func(_ context.Context, e LogEntry) { mu.Lock(); entries = append(entries, e); mu.Unlock() }

	if _, err := m.Connect(context.Background(), []Hop{hopFor(srv, Auth{Password: "bad"})}, SessionParams{HostID: "h"}, &prompt{accept: true}); err == nil {
		t.Fatal("expected failure")
	}
	s, err := m.Connect(context.Background(), []Hop{hopFor(srv, Auth{Password: "pw"})}, SessionParams{HostID: "h", Record: true, Source: "1.2.3.4"}, &prompt{accept: true})
	if err != nil {
		t.Fatal(err)
	}
	a, _ := s.Attach(0)
	readUntil(t, a, "$ ")
	_ = s.Write([]byte("secret-input\nexit\n"))
	<-s.Done()
	time.Sleep(200 * time.Millisecond)

	mu.Lock()
	defer mu.Unlock()
	if len(entries) != 2 || entries[0].Result != "failed" || entries[0].Error != "auth_failed" || entries[1].Result != "ok" || entries[1].Recording == "" {
		t.Fatalf("entries: %+v", entries)
	}
	if entries[1].Method != "password" || entries[1].Source != "1.2.3.4" {
		t.Fatalf("entry: %+v", entries[1])
	}
	blob, err := store.Get(context.Background(), entries[1].Recording)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(blob), "welcome") {
		t.Fatal("recording must be encrypted at rest")
	}
	plain, err := env.Open(blob, []byte(entries[1].Recording))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.HasPrefix(string(plain), `{"version":2`) || !strings.Contains(string(plain), "welcome alice") {
		t.Fatalf("asciicast: %q", plain)
	}
	if strings.Contains(string(plain), "secret-input") && !strings.Contains(string(plain), "echo:secret-input") {
		t.Fatal("input must not be recorded")
	}
	n, err := m.PruneRecordings(context.Background(), -time.Hour)
	if err != nil || n != 1 {
		t.Fatalf("prune n=%d err=%v", n, err)
	}
}

func TestCodeMapping(t *testing.T) {
	for err, want := range map[error]string{
		ErrHostKeyChanged: "host_key_changed", ErrHostKeyRejected: "host_key_rejected", ErrAuthFailed: "auth_failed",
		ErrBadTarget: "target_not_allowed", ErrTooManyHops: "too_many_hops", ErrTooManySessions: "too_many_sessions",
		context.DeadlineExceeded: "timeout", errors.New("x"): "connect_failed",
	} {
		if got := Code(err); got != want {
			t.Errorf("%v -> %s want %s", err, got, want)
		}
	}
}

func TestTestResultStages(t *testing.T) {
	srv := sshtest.StartT(t, "pw")
	m := newMgr()
	h := func(pw string, known ...string) []Hop { return []Hop{hopFor(srv, Auth{Password: pw}, known...)} }
	ctx := context.Background()

	if r := m.Test(ctx, h("pw")); r.HostKey != "unknown" || r.Auth != "skipped" || r.Fingerprint != srv.Fingerprint() || r.TCP != "ok" {
		t.Fatalf("unknown key: %+v", r)
	}
	if r := m.Test(ctx, h("pw", srv.Fingerprint())); r.Auth != "ok" || r.HostKey != "known" || r.Error != "" {
		t.Fatalf("ok: %+v", r)
	}
	if r := m.Test(ctx, h("bad", srv.Fingerprint())); r.Auth != "failed" || r.Error != "auth_failed" {
		t.Fatalf("auth: %+v", r)
	}
	if r := m.Test(ctx, h("pw", "SHA256:old")); r.HostKey != "changed" || r.Error != "host_key_changed" {
		t.Fatalf("changed: %+v", r)
	}
	m.Policy = DialPolicy{}
	if r := m.Test(ctx, h("pw")); r.Error != "target_not_allowed" {
		t.Fatalf("policy: %+v", r)
	}
}

func TestExecAndInstallKey(t *testing.T) {
	srv := sshtest.StartT(t, "pw")
	srv.Home = t.TempDir()
	m := newMgr()
	hops := []Hop{hopFor(srv, Auth{Password: "pw"}, srv.Fingerprint())}
	ctx := context.Background()
	if _, err := m.InstallKey(ctx, hops, "not a key"); err == nil {
		t.Fatal("invalid key must be rejected before connecting")
	}
	_, pub := sshtest.NewKey("")
	line := strings.TrimSpace(string(ssh.MarshalAuthorizedKey(pub))) + " comment; rm -rf /"
	if got, err := m.InstallKey(ctx, hops, line); err != nil || got != "added" {
		t.Fatalf("first: %q %v", got, err)
	}
	if got, err := m.InstallKey(ctx, hops, line); err != nil || got != "exists" {
		t.Fatalf("duplicate: %q %v", got, err)
	}
	b, _ := os.ReadFile(filepath.Join(srv.Home, ".ssh", "authorized_keys"))
	if strings.Count(string(b), "ssh-ed25519") != 1 || strings.Contains(string(b), "rm -rf") {
		t.Fatalf("authorized_keys: %q", b)
	}
	for p, want := range map[string]os.FileMode{".ssh": 0o700, ".ssh/authorized_keys": 0o600} {
		st, err := os.Stat(filepath.Join(srv.Home, p))
		if err != nil || st.Mode().Perm() != want {
			t.Fatalf("%s mode %v err %v", p, st, err)
		}
	}
	r := m.Exec(ctx, hops, "echo out; echo err >&2; exit 4", "", 5*time.Second)
	if r.ExitCode != 4 || !strings.Contains(r.Output, "out") || !strings.Contains(r.Output, "err") {
		t.Fatalf("exec: %+v", r)
	}
	// Unknown host keys never run batch commands.
	r = m.Exec(ctx, []Hop{hopFor(srv, Auth{Password: "pw"})}, "true", "", 3*time.Second)
	if r.Error != "host_key_rejected" {
		t.Fatalf("got %+v", r)
	}
}

func TestGenerateAndInspectKeys(t *testing.T) {
	for _, tc := range []struct{ kind, pass, typ string }{{"", "", "ssh-ed25519"}, {"ed25519", "pp", "ssh-ed25519"}} {
		priv, info, err := GenerateKey(tc.kind, tc.pass, "me@nyxholm")
		if err != nil || info.Type != tc.typ || !strings.HasPrefix(info.Fingerprint, "SHA256:") {
			t.Fatalf("generate %+v: %v %+v", tc, err, info)
		}
		got, err := InspectKey(priv, tc.pass)
		if err != nil || got.Fingerprint != info.Fingerprint || got.PublicKey != info.PublicKey {
			t.Fatalf("inspect: %v %+v vs %+v", err, got, info)
		}
		if tc.pass != "" {
			if g, _ := InspectKey(priv, ""); !g.NeedsPassphrase {
				t.Fatal("encrypted key must ask for a passphrase")
			}
			if _, err := InspectKey(priv, "wrong"); err == nil {
				t.Fatal("wrong passphrase")
			}
		}
	}
	if _, _, err := GenerateKey("dsa", "", ""); err == nil {
		t.Fatal("unsupported type")
	}
	if _, err := InspectKey("garbage", ""); err == nil {
		t.Fatal("garbage must fail")
	}
	if testing.Short() {
		return
	}
	priv, info, err := GenerateKey("rsa4096", "", "")
	if err != nil || info.Type != "ssh-rsa" {
		t.Fatalf("rsa: %v %+v", err, info)
	}
	if got, err := InspectKey(priv, ""); err != nil || got.Fingerprint != info.Fingerprint {
		t.Fatalf("rsa inspect: %v", err)
	}
}
