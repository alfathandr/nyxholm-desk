package sftpx

import (
	"bytes"
	"context"
	"crypto/rand"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/objstore"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx/sshtest"
)

type world struct {
	m      *Manager
	e      *Engine
	a, b   *Conn
	ha, hb string
	r2     *objstore.Memory
}

func newWorld(t *testing.T) *world {
	t.Helper()
	mgr := sshx.NewManager(slog.New(slog.NewTextHandler(io.Discard, nil)))
	mgr.Policy = sshx.DialPolicy{AllowLoopback: true}
	m := NewManager(mgr)
	open := func(name string) (*Conn, string) {
		srv := sshtest.StartT(t, "pw")
		srv.Home = t.TempDir()
		c, err := m.Open(context.Background(), name, name, []sshx.Hop{{Address: srv.Host, Port: srv.Port, User: "alice", Auth: sshx.Auth{Password: "pw"}, KnownFingerprints: []string{srv.Fingerprint()}}})
		if err != nil {
			t.Fatal(err)
		}
		return c, srv.Home
	}
	a, ha := open("a")
	b, hb := open("b")
	t.Cleanup(m.CloseAll)
	r2 := objstore.NewMemory()
	e := NewEngine(m, r2)
	ctx, cancel := context.WithCancel(context.Background())
	e.Start(ctx)
	t.Cleanup(func() { cancel(); e.Wait() })
	return &world{m: m, e: e, a: a, b: b, ha: ha, hb: hb, r2: r2}
}

func (w *world) await(t *testing.T, id string, states ...string) Transfer {
	t.Helper()
	deadline := time.Now().Add(15 * time.Second)
	for time.Now().Before(deadline) {
		for _, x := range w.e.Snapshot() {
			if x.ID == id {
				for _, s := range states {
					if x.State == s {
						return x
					}
				}
			}
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("transfer %s never reached %v: %+v", id, states, w.e.Snapshot())
	return Transfer{}
}

func host(c *Conn, p string) Endpoint { return Endpoint{Kind: "host", ConnID: c.ID, Path: p} }

func TestHostToHostFileAndDirectory(t *testing.T) {
	w := newWorld(t)
	data := make([]byte, 3<<20)
	_, _ = rand.Read(data)
	_ = os.WriteFile(filepath.Join(w.ha, "big.bin"), data, 0o644)
	tr, err := w.e.Add(host(w.a, "big.bin"), host(w.b, "copies/big.bin"))
	if err != nil {
		t.Fatal(err)
	}
	done := w.await(t, tr.ID, StateDone, StateFailed)
	if done.State != StateDone || done.Bytes != int64(len(data)) || done.Total != int64(len(data)) {
		t.Fatalf("file: %+v", done)
	}
	if got, _ := os.ReadFile(filepath.Join(w.hb, "copies/big.bin")); !bytes.Equal(got, data) {
		t.Fatal("content differs")
	}
	_ = os.MkdirAll(filepath.Join(w.ha, "site/css"), 0o755)
	_ = os.WriteFile(filepath.Join(w.ha, "site/index.html"), []byte("<h1>x</h1>"), 0o644)
	_ = os.WriteFile(filepath.Join(w.ha, "site/css/a.css"), []byte("a{}"), 0o644)
	tr, _ = w.e.Add(host(w.a, "site"), host(w.b, "mirror"))
	if d := w.await(t, tr.ID, StateDone, StateFailed); d.State != StateDone || d.Files != 2 {
		t.Fatalf("dir: %+v", d)
	}
	if b, _ := os.ReadFile(filepath.Join(w.hb, "mirror/css/a.css")); string(b) != "a{}" {
		t.Fatal("nested file")
	}
}

func TestResumeContinuesFromPartialDestination(t *testing.T) {
	w := newWorld(t)
	data := make([]byte, 2<<20)
	_, _ = rand.Read(data)
	_ = os.WriteFile(filepath.Join(w.ha, "f.bin"), data, 0o644)
	// A previous attempt left the first 700 KB at the destination.
	_ = os.WriteFile(filepath.Join(w.hb, "f.bin"+PartSuffix), data[:700<<10], 0o644)
	tr, _ := w.e.Add(host(w.a, "f.bin"), host(w.b, "f.bin"))
	done := w.await(t, tr.ID, StateDone, StateFailed)
	if done.State != StateDone {
		t.Fatalf("%+v", done)
	}
	if got, _ := os.ReadFile(filepath.Join(w.hb, "f.bin")); !bytes.Equal(got, data) {
		t.Fatal("resumed file must equal the source")
	}
	if _, err := os.Stat(filepath.Join(w.hb, "f.bin"+PartSuffix)); err == nil {
		t.Fatal("the partial file must be renamed away on completion")
	}
	// An older finished file at the destination is replaced, never appended to (it is not a partial copy).
	_ = os.WriteFile(filepath.Join(w.hb, "g.bin"), bytes.Repeat([]byte("z"), 5000), 0o644)
	_ = os.WriteFile(filepath.Join(w.ha, "g.bin"), []byte("short"), 0o644)
	tr, _ = w.e.Add(host(w.a, "g.bin"), host(w.b, "g.bin"))
	w.await(t, tr.ID, StateDone)
	if got, _ := os.ReadFile(filepath.Join(w.hb, "g.bin")); string(got) != "short" {
		t.Fatalf("overwrite: %q", got)
	}
}

func TestHostToR2AndBack(t *testing.T) {
	w := newWorld(t)
	_ = os.MkdirAll(filepath.Join(w.ha, "docs"), 0o755)
	_ = os.WriteFile(filepath.Join(w.ha, "docs/a.txt"), []byte("alpha"), 0o644)
	_ = os.WriteFile(filepath.Join(w.ha, "docs/b.txt"), []byte("beta"), 0o644)
	tr, err := w.e.Add(host(w.a, "docs"), Endpoint{Kind: "r2", Path: "stash/docs"})
	if err != nil {
		t.Fatal(err)
	}
	if d := w.await(t, tr.ID, StateDone, StateFailed); d.State != StateDone || d.Files != 2 {
		t.Fatalf("up: %+v", d)
	}
	if b, err := w.r2.Get(context.Background(), R2Prefix+"stash/docs/a.txt"); err != nil || string(b) != "alpha" {
		t.Fatalf("object: %q %v", b, err)
	}
	tr, _ = w.e.Add(Endpoint{Kind: "r2", Path: "stash/docs"}, host(w.b, "restored"))
	if d := w.await(t, tr.ID, StateDone, StateFailed); d.State != StateDone {
		t.Fatalf("down: %+v", d)
	}
	if b, _ := os.ReadFile(filepath.Join(w.hb, "restored/b.txt")); string(b) != "beta" {
		t.Fatal("restored content")
	}
	// R2 endpoints are confined to the files/ prefix: the vault backups next to it are unreachable.
	_ = w.r2.Put(context.Background(), "vault/2026-01-01.enc", []byte("secret"))
	tr, _ = w.e.Add(Endpoint{Kind: "r2", Path: "../vault/2026-01-01.enc"}, host(w.b, "leak"))
	_ = tr
	if _, err := w.e.Add(Endpoint{Kind: "r2", Path: "a/../../vault"}, host(w.b, "x")); err == nil {
		t.Fatal("path traversal must be refused")
	}
}

func TestPauseResumeCancelRetryAndConcurrencyLimit(t *testing.T) {
	w := newWorld(t)
	w.e.SetParallel(1)
	big := make([]byte, 40<<20)
	_, _ = rand.Read(big)
	_ = os.WriteFile(filepath.Join(w.ha, "one.bin"), big, 0o644)
	_ = os.WriteFile(filepath.Join(w.ha, "two.bin"), []byte("small"), 0o644)
	t1, _ := w.e.Add(host(w.a, "one.bin"), host(w.b, "one.bin"))
	t2, _ := w.e.Add(host(w.a, "two.bin"), host(w.b, "two.bin"))
	running := func() int {
		n := 0
		for _, x := range w.e.Snapshot() {
			if x.State == StateRunning {
				n++
			}
		}
		return n
	}
	for i := 0; i < 50; i++ {
		if running() > 1 {
			t.Fatal("never more than the configured parallelism")
		}
		time.Sleep(5 * time.Millisecond)
	}
	if !w.e.Pause(t1.ID) {
		t.Skip("transfer finished before it could be paused")
	}
	if d := w.await(t, t1.ID, StatePaused, StateDone); d.State == StatePaused {
		w.await(t, t2.ID, StateDone) // the queue moves on while the first one is paused
		if !w.e.Resume(t1.ID) {
			t.Fatal("resume")
		}
		w.await(t, t1.ID, StateDone)
	}
	if got, _ := os.ReadFile(filepath.Join(w.hb, "one.bin")); !bytes.Equal(got, big) {
		t.Fatal("paused then resumed transfer must produce an identical file")
	}
	// Failed transfers can be retried.
	t3, _ := w.e.Add(host(w.a, "missing.bin"), host(w.b, "missing.bin"))
	if d := w.await(t, t3.ID, StateFailed); d.Error != "not_found" {
		t.Fatalf("error code: %+v", d)
	}
	_ = os.WriteFile(filepath.Join(w.ha, "missing.bin"), []byte("now here"), 0o644)
	if !w.e.Resume(t3.ID) {
		t.Fatal("retry")
	}
	w.await(t, t3.ID, StateDone)
	if !w.e.Remove(t3.ID) || w.e.Remove("nope") {
		t.Fatal("remove finished only")
	}
}

func TestSyncPlanDryRunThenApply(t *testing.T) {
	w := newWorld(t)
	now := time.Now()
	write := func(root, rel, content string, mt time.Time) {
		p := filepath.Join(root, rel)
		_ = os.MkdirAll(filepath.Dir(p), 0o755)
		_ = os.WriteFile(p, []byte(content), 0o644)
		_ = os.Chtimes(p, mt, mt)
	}
	write(w.ha, "site/new.txt", "new", now)
	write(w.ha, "site/same.txt", "same", now)
	write(w.ha, "site/changed.txt", "version-two", now)
	write(w.hb, "mirror/same.txt", "same", now)
	write(w.hb, "mirror/changed.txt", "v1", now.Add(-time.Hour))
	write(w.hb, "mirror/extra.txt", "extra", now)
	src, dst := host(w.a, "site"), host(w.b, "mirror")

	plan, err := w.e.Plan(context.Background(), src, dst, false)
	if err != nil {
		t.Fatal(err)
	}
	got := map[string]string{}
	for _, a := range plan {
		got[a.Path] = a.Op
	}
	if len(got) != 2 || got["new.txt"] != "copy" || got["changed.txt"] != "update" {
		t.Fatalf("plan: %v", got)
	}
	// A dry run changes nothing.
	if _, err := os.Stat(filepath.Join(w.hb, "mirror/new.txt")); err == nil {
		t.Fatal("dry run must not write")
	}
	withDel, _ := w.e.Plan(context.Background(), src, dst, true)
	if len(withDel) != 3 {
		t.Fatalf("with delete: %v", withDel)
	}
	ts, err := w.e.CopyPlanned(src, dst, withDel)
	if err != nil || len(ts) != 2 {
		t.Fatalf("queue: %v %d", err, len(ts))
	}
	for _, x := range ts {
		w.await(t, x.ID, StateDone)
	}
	if n, _ := w.e.ApplyDeletes(dst, withDel); n != 1 {
		t.Fatalf("deleted %d", n)
	}
	if b, _ := os.ReadFile(filepath.Join(w.hb, "mirror/changed.txt")); string(b) != "version-two" {
		t.Fatal("update applied")
	}
	if _, err := os.Stat(filepath.Join(w.hb, "mirror/extra.txt")); err == nil {
		t.Fatal("extra removed")
	}
	if again, _ := w.e.Plan(context.Background(), src, dst, true); len(again) != 0 {
		t.Fatalf("converged, got %v", again)
	}
}

func TestListR2ShowsImmediateChildrenOnly(t *testing.T) {
	w := newWorld(t)
	ctx := context.Background()
	for _, k := range []string{"files/a.txt", "files/docs/b.txt", "files/docs/deep/c.txt", "files/other/d.txt", "vault/secret.enc"} {
		_ = w.r2.Put(ctx, k, []byte("x"))
	}
	root, err := w.e.ListR2(ctx, "")
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	for _, e := range root {
		names = append(names, e.Name)
	}
	if len(root) != 3 || names[0] != "docs" || names[1] != "other" || names[2] != "a.txt" || !root[0].IsDir {
		t.Fatalf("root: %v", names)
	}
	sub, _ := w.e.ListR2(ctx, "docs")
	if len(sub) != 2 || sub[0].Name != "deep" || sub[1].Name != "b.txt" || sub[1].Path != "/docs/b.txt" {
		t.Fatalf("sub: %+v", sub)
	}
	if _, err := w.e.ListR2(ctx, "../vault"); err == nil {
		t.Fatal("must not escape the files prefix")
	}
}
