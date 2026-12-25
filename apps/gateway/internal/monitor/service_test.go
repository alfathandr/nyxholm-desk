package monitor

import (
	"context"
	"database/sql"
	"io"
	"log/slog"
	"runtime"
	"strings"
	"testing"
	"time"

	_ "modernc.org/sqlite"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx/sshtest"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

func newSvc(t *testing.T) (*Service, *sql.DB) {
	t.Helper()
	st, err := store.Open(context.Background(), t.TempDir()+"/m.db")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	env, _ := crypto.NewEnvelope(make([]byte, 32))
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	mgr := sshx.NewManager(log)
	mgr.Policy = sshx.DialPolicy{AllowLoopback: true}
	n := NewNotifier(st.DB, env, log, nil, "mailto:test@example.com")
	svc := New(st.DB, env, mgr, n, log)
	svc.Light = 100 * time.Millisecond
	return svc, st.DB
}

func cfgFor(srv *sshtest.Server, label string) Config {
	return Config{HostID: "h1", Label: label, Address: srv.Host, Hops: []StoredHop{{Address: srv.Host, Port: srv.Port, User: "alice", Password: "pw", Known: []string{srv.Fingerprint()}}}}
}

func TestRegisterRequiresTrustedKeyAndSealsCredentials(t *testing.T) {
	svc, db := newSvc(t)
	srv := sshtest.StartT(t, "pw")
	c := cfgFor(srv, "box")
	c.Hops[0].Known = nil
	if err := svc.Register(context.Background(), c); err != ErrNeedsKnownKey {
		t.Fatalf("got %v", err)
	}
	c = cfgFor(srv, "box")
	ctx, cancel := context.WithCancel(context.Background())
	svc.root = ctx
	if err := svc.Register(ctx, c); err != nil {
		t.Fatal(err)
	}
	var enc []byte
	if err := db.QueryRow(`SELECT enc_hops FROM mon_hosts WHERE host_id='h1'`).Scan(&enc); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(enc), "pw") || strings.Contains(string(enc), srv.Host) {
		t.Fatal("credentials must be sealed at rest")
	}
	cancel()
	svc.Wait()
}

func TestCollectsRealMetricsOverSSHAndKeepsHistory(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("linux only")
	}
	svc, _ := newSvc(t)
	srv := sshtest.StartT(t, "pw")
	ctx, cancel := context.WithCancel(context.Background())
	svc.root = ctx
	c := cfgFor(srv, "box")
	c.Thresholds = Thresholds{DiskPct: 100} // the CI machine's small mounts may legitimately be nearly full
	if err := svc.Register(ctx, c); err != nil {
		t.Fatal(err)
	}
	var st *HostStatus
	deadline := time.Now().Add(15 * time.Second)
	for time.Now().Before(deadline) {
		h, err := svc.Get(ctx, "h1")
		if err == nil && h.State == "ok" && h.Sample != nil && h.Sample.CPU >= 0 && len(h.Disks) > 0 && h.Sample.RX >= 0 {
			if hist, _ := svc.Metrics(ctx, "h1", "24h"); len(hist) >= 3 {
				st = h
				break
			}
		}
		time.Sleep(150 * time.Millisecond)
	}
	if st == nil {
		h, _ := svc.Get(ctx, "h1")
		t.Fatalf("no healthy status in time: %+v", h)
	}
	if st.Cores == 0 || st.OS == "" || st.Sample.MemPct <= 0 {
		t.Fatalf("status: %+v", st)
	}
	if _, err := svc.Metrics(ctx, "h1", "bogus"); err == nil {
		t.Fatal("bad range")
	}
	if _, err := svc.Metrics(ctx, "nope", "24h"); err != ErrNotFound {
		t.Fatalf("unknown host: %v", err)
	}
	cancel()
	svc.Wait()
}

func TestUnreachableHostRaisesAndRecoversAlert(t *testing.T) {
	svc, db := newSvc(t)
	srv := sshtest.StartT(t, "pw")
	c := cfgFor(srv, "flaky")
	c.Thresholds = Thresholds{FailuresToDown: 2}
	ctx, cancel := context.WithCancel(context.Background())
	svc.root = ctx
	// Point at a wrong password so every collection fails.
	c.Hops[0].Password = "wrong"
	if err := svc.Register(ctx, c); err != nil {
		t.Fatal(err)
	}
	waitFor(t, 45*time.Second, func() bool {
		h, err := svc.Get(ctx, "h1")
		return err == nil && h.State == "unreachable"
	})
	var n int
	_ = db.QueryRow(`SELECT COUNT(*) FROM notifications WHERE title LIKE '%unreachable%' AND severity='danger'`).Scan(&n)
	if n != 1 {
		t.Fatalf("exactly one alert (cooldown), got %d", n)
	}
	// Fix the credential: the collector reconnects, recovers, and sends a recovery notification.
	c.Hops[0].Password = "pw"
	if err := svc.Register(ctx, c); err != nil {
		t.Fatal(err)
	}
	waitFor(t, 45*time.Second, func() bool {
		_ = db.QueryRow(`SELECT COUNT(*) FROM notifications WHERE severity='success'`).Scan(&n)
		return n >= 1
	})
	cancel()
	svc.Wait()
}

func waitFor(t *testing.T, d time.Duration, f func() bool) {
	t.Helper()
	end := time.Now().Add(d)
	for time.Now().Before(end) {
		if f() {
			return
		}
		time.Sleep(100 * time.Millisecond)
	}
	t.Fatal("condition not reached in time")
}

func TestActionCommandsValidateEverything(t *testing.T) {
	for _, name := range []string{"nginx.service", "docker.service", "systemd-resolved.service", "getty@tty1.service"} {
		if _, err := ServiceCommand(name, "restart"); err != nil {
			t.Errorf("%s: %v", name, err)
		}
	}
	for _, bad := range []string{"nginx", "a; rm -rf /.service", "../x.service", "a b.service", "$(id).service", "'.service", ""} {
		if _, err := ServiceCommand(bad, "restart"); err == nil {
			t.Errorf("must reject %q", bad)
		}
	}
	if _, err := ServiceCommand("nginx.service", "mask"); err == nil {
		t.Error("verb allowlist")
	}
	if _, err := ServiceCommand("nginx.service", "restart; reboot"); err == nil {
		t.Error("verb injection")
	}
	if c, err := ContainerCommand("web-1", "restart"); err != nil || !strings.Contains(c, "docker restart -- 'web-1'") {
		t.Errorf("container: %q %v", c, err)
	}
	for _, bad := range []string{"-rf", "a b", "a;b", "$(x)", ""} {
		if _, err := ContainerCommand(bad, "stop"); err == nil {
			t.Errorf("must reject container %q", bad)
		}
	}
	if _, err := ContainerCommand("web", "rm"); err == nil {
		t.Error("container verb allowlist")
	}
	if c, err := LogsCommand("service", "nginx.service", 9999); err != nil || !strings.Contains(c, "-n 500") {
		t.Errorf("logs cap: %q %v", c, err)
	}
	if _, err := LogsCommand("file", "/etc/shadow", 10); err == nil {
		t.Error("logs kind allowlist")
	}
}

func TestRunExecutesActionsOnTheHost(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("linux only")
	}
	svc, _ := newSvc(t)
	srv := sshtest.StartT(t, "pw")
	ctx, cancel := context.WithCancel(context.Background())
	svc.root = ctx
	if err := svc.Register(ctx, cfgFor(srv, "box")); err != nil {
		t.Fatal(err)
	}
	waitFor(t, 45*time.Second, func() bool {
		h, err := svc.Get(ctx, "h1")
		return err == nil && h.Sample != nil
	})
	res, err := svc.Run(ctx, "h1", "echo hello-from-host")
	if err != nil || !res.OK || res.Output != "hello-from-host" {
		t.Fatalf("run: %+v %v", res, err)
	}
	res, _ = svc.Run(ctx, "h1", "exit 3")
	if res.OK {
		t.Fatal("non-zero exit must report failure")
	}
	if _, err := svc.Run(ctx, "ghost", "true"); err != ErrNotFound {
		t.Fatalf("unknown host: %v", err)
	}
	cancel()
	svc.Wait()
	if err := svc.Unregister(context.Background(), "h1"); err != nil {
		t.Fatal(err)
	}
	if _, err := svc.Get(context.Background(), "h1"); err != ErrNotFound {
		t.Fatal("unregister removes the host")
	}
}

func TestNotifierSettingsQuietHoursAndRead(t *testing.T) {
	svc, _ := newSvc(t)
	n := svc.Notifier
	ctx := context.Background()
	if s := n.Settings(ctx); !s.Push || s.QuietStart != -1 {
		t.Fatalf("defaults: %+v", s)
	}
	loc, _ := time.LoadLocation("Asia/Jakarta")
	at := func(h int) time.Time { return time.Date(2026, 1, 5, h, 30, 0, 0, loc) }
	wrap := NotifySettings{QuietStart: 22, QuietEnd: 7}
	for h, want := range map[int]bool{23: true, 3: true, 6: true, 7: false, 12: false, 21: false, 22: true} {
		if wrap.Quiet(at(h)) != want {
			t.Errorf("wrap hour %d", h)
		}
	}
	if (NotifySettings{QuietStart: -1, QuietEnd: -1}).Quiet(at(3)) {
		t.Error("off")
	}
	if err := n.SetSettings(ctx, NotifySettings{Push: false, QuietStart: 1, QuietEnd: 2}); err != nil {
		t.Fatal(err)
	}
	if s := n.Settings(ctx); s.Push || s.QuietStart != 1 {
		t.Fatalf("persisted: %+v", s)
	}
	n.Notify(ctx, "monitor", "danger", "T", "B", "h1")
	list, unread, _ := n.List(ctx, 10, false)
	if len(list) != 1 || unread != 1 {
		t.Fatalf("list: %v %d", list, unread)
	}
	_ = n.MarkRead(ctx, list[0].ID)
	if _, unread, _ = n.List(ctx, 10, false); unread != 0 {
		t.Fatal("mark read")
	}
	pub, err := n.PublicKey(ctx)
	pub2, _ := n.PublicKey(ctx)
	if err != nil || len(pub) < 80 || pub != pub2 {
		t.Fatalf("vapid key must be stable: %q", pub)
	}
}

type fakeEmailer struct{ subjects []string }

func (f *fakeEmailer) Send(_ context.Context, subject, _ string) error {
	f.subjects = append(f.subjects, subject)
	return nil
}

func TestNotifierDailyDedupeAndEmailSeverityFilter(t *testing.T) {
	svc, _ := newSvc(t)
	n := svc.Notifier
	ctx := context.Background()
	now := time.Date(2026, 6, 1, 10, 0, 0, 0, time.UTC)
	n.now = func() time.Time { return now }
	em := &fakeEmailer{}
	n.Email = em
	if err := n.SetSettings(ctx, NotifySettings{Push: false, Email: true, QuietStart: -1, QuietEnd: -1}); err != nil {
		t.Fatal(err)
	}

	// Duplicate monitor alert within 24h (e.g. after gateway restart) is suppressed.
	n.Notify(ctx, "monitor", "danger", "Sovereign SG is unreachable", "3 failed", "h1")
	now = now.Add(2 * time.Hour)
	n.Notify(ctx, "monitor", "danger", "Sovereign SG is unreachable", "3 failed", "h1")
	if len(em.subjects) != 1 {
		t.Fatalf("want 1 email within 24h, got %d (%v)", len(em.subjects), em.subjects)
	}

	// Info and recovery notifications do not trigger warning emails.
	n.Notify(ctx, "mail.new", "info", "Sender", "Hello", "/mail")
	n.Notify(ctx, "monitor", "success", "Sovereign SG is unreachable", "Back to normal", "h1")
	if len(em.subjects) != 1 {
		t.Fatalf("info/recovery must not send alert email, got %d (%v)", len(em.subjects), em.subjects)
	}

	// After 24h, a recurring alert notifies once again.
	now = now.Add(23 * time.Hour)
	n.Notify(ctx, "monitor", "danger", "Sovereign SG is unreachable", "3 failed", "h1")
	if len(em.subjects) != 2 {
		t.Fatalf("want 2nd email after 24h, got %d", len(em.subjects))
	}
}
