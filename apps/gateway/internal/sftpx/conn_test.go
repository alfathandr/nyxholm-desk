package sftpx

import (
	"archive/zip"
	"bytes"
	"context"
	"errors"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx/sshtest"
)

func setup(t *testing.T) (*Manager, *Conn, string) {
	t.Helper()
	srv := sshtest.StartT(t, "pw")
	srv.Home = t.TempDir()
	mgr := sshx.NewManager(slog.New(slog.NewTextHandler(io.Discard, nil)))
	mgr.Policy = sshx.DialPolicy{AllowLoopback: true}
	m := NewManager(mgr)
	hops := []sshx.Hop{{Address: srv.Host, Port: srv.Port, User: "alice", Auth: sshx.Auth{Password: "pw"}, KnownFingerprints: []string{srv.Fingerprint()}}}
	c, err := m.Open(context.Background(), "h1", "box", hops)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(m.CloseAll)
	return m, c, srv.Home
}

func TestOpenRefusesUntrustedHostKeys(t *testing.T) {
	srv := sshtest.StartT(t, "pw")
	m := NewManager(func() *sshx.Manager {
		x := sshx.NewManager(slog.New(slog.NewTextHandler(io.Discard, nil)))
		x.Policy = sshx.DialPolicy{AllowLoopback: true}
		return x
	}())
	_, err := m.Open(context.Background(), "h", "x", []sshx.Hop{{Address: srv.Host, Port: srv.Port, User: "a", Auth: sshx.Auth{Password: "pw"}}})
	if !errors.Is(err, sshx.ErrHostKeyRejected) {
		t.Fatalf("got %v", err)
	}
}

func TestListStatMkdirRenameRemoveChmodSymlink(t *testing.T) {
	_, c, home := setup(t)
	_ = os.WriteFile(filepath.Join(home, "b.txt"), []byte("hello"), 0o640)
	_ = os.Mkdir(filepath.Join(home, "adir"), 0o755)
	_ = os.WriteFile(filepath.Join(home, ".hidden"), []byte("x"), 0o600)

	dir, list, err := c.List("")
	if err != nil || dir != c.Home {
		t.Fatalf("list: %v %v", dir, err)
	}
	var names []string
	for _, e := range list {
		names = append(names, e.Name)
	}
	if strings.Join(names, ",") != "adir,.hidden,b.txt" { // directories first, then case-insensitive name
		t.Fatalf("order: %v", names)
	}
	if e := list[2]; e.Size != 5 || e.Perm != 0o640 || e.IsDir || !strings.HasPrefix(e.Mode, "-rw-r-----") {
		t.Fatalf("entry: %+v", e)
	}
	if err := c.Mkdir("x/y/z", true); err != nil {
		t.Fatal(err)
	}
	if err := c.Mkdir("x/q", false); err != nil {
		t.Fatal(err)
	}
	if err := c.Rename("b.txt", "x/moved.txt"); err != nil {
		t.Fatal(err)
	}
	if _, err := c.Stat("b.txt"); !IsNotExist(err) {
		t.Fatalf("source gone: %v", err)
	}
	if err := c.Chmod("x/moved.txt", 0o600); err != nil {
		t.Fatal(err)
	}
	if e, _ := c.Stat("x/moved.txt"); e.Perm != 0o600 {
		t.Fatalf("chmod: %o", e.Perm)
	}
	if err := c.Symlink("x/moved.txt", "lnk"); err != nil {
		t.Fatal(err)
	}
	if e, err := c.Stat("lnk"); err != nil || !e.IsLink || !strings.HasSuffix(e.LinkTarget, "x/moved.txt") {
		t.Fatalf("symlink: %+v %v", e, err)
	}
	if err := c.Remove("x", false); err == nil {
		t.Fatal("non-empty directory needs recursive")
	}
	if err := c.Remove("x", true); err != nil {
		t.Fatal(err)
	}
	if _, err := c.Stat("x"); !IsNotExist(err) {
		t.Fatal("recursive remove")
	}
}

func TestPathSafety(t *testing.T) {
	_, c, home := setup(t)
	for _, p := range []string{"a\x00b", strings.Repeat("a", 5000)} {
		if _, err := c.Clean(p); err == nil {
			t.Errorf("must reject %.20q", p)
		}
	}
	if err := c.Remove("/", true); err == nil {
		t.Fatal("never delete the root")
	}
	if err := c.Remove(c.Home, true); err == nil {
		t.Fatal("never delete the home directory")
	}
	if err := c.Rename("/", "/x"); err == nil {
		t.Fatal("never rename the root")
	}
	if p, _ := c.Clean("../../etc/passwd"); p != "/etc/passwd" && !strings.HasPrefix(p, "/") {
		t.Fatalf("cleaned: %q", p)
	}
	_ = home
}

func TestEditorSafeWriteAndConflictDetection(t *testing.T) {
	_, c, home := setup(t)
	file := filepath.Join(home, "app.conf")
	_ = os.WriteFile(file, []byte("v1"), 0o640)
	data, info, err := c.ReadFile("app.conf", MaxEditBytes)
	if err != nil || string(data) != "v1" {
		t.Fatalf("read: %q %v", data, err)
	}
	// Someone else changes the file after we opened it.
	time.Sleep(1100 * time.Millisecond)
	_ = os.WriteFile(file, []byte("v1-external"), 0o640)
	if _, err := c.WriteFile("app.conf", []byte("mine"), &info); !errors.Is(err, ErrConflict) {
		t.Fatalf("expected conflict, got %v", err)
	}
	if b, _ := os.ReadFile(file); string(b) != "v1-external" {
		t.Fatal("a conflicting save must not touch the file")
	}
	// Re-read, then the save succeeds, keeps the permissions and leaves no temp files behind.
	_, info, _ = c.ReadFile("app.conf", MaxEditBytes)
	out, err := c.WriteFile("app.conf", []byte("mine"), &info)
	if err != nil || out.Size != 4 {
		t.Fatalf("save: %+v %v", out, err)
	}
	st, _ := os.Stat(file)
	if st.Mode().Perm() != 0o640 {
		t.Fatalf("permissions preserved: %v", st.Mode())
	}
	ents, _ := os.ReadDir(home)
	for _, e := range ents {
		if strings.HasSuffix(e.Name(), ".tmp") {
			t.Fatalf("temp file left behind: %s", e.Name())
		}
	}
	// Deleted meanwhile counts as a conflict; the size limit is enforced both ways.
	_ = os.Remove(file)
	if _, err := c.WriteFile("app.conf", []byte("x"), &info); !errors.Is(err, ErrConflict) {
		t.Fatalf("deleted: %v", err)
	}
	big := make([]byte, MaxEditBytes+1)
	if _, err := c.WriteFile("big", big, nil); !errors.Is(err, ErrTooBig) {
		t.Fatal("write limit")
	}
	_ = os.WriteFile(filepath.Join(home, "big"), big, 0o644)
	if _, _, err := c.ReadFile("big", MaxEditBytes); !errors.Is(err, ErrTooBig) {
		t.Fatal("read limit")
	}
	_ = os.Mkdir(filepath.Join(home, "d"), 0o755)
	if _, _, err := c.ReadFile("d", MaxEditBytes); !errors.Is(err, ErrNotFile) {
		t.Fatalf("directory: %v", err)
	}
	// A brand new file can be created without an expectation.
	if _, err := c.WriteFile("new.txt", []byte("n"), nil); err != nil {
		t.Fatal(err)
	}
}

func TestChunkedResumableUpload(t *testing.T) {
	_, c, home := setup(t)
	part1, part2 := bytes.Repeat([]byte("a"), 1000), bytes.Repeat([]byte("b"), 500)
	n, err := c.WriteChunk("up.bin", 0, part1)
	if err != nil || n != 1000 {
		t.Fatalf("chunk 1: %d %v", n, err)
	}
	// A replayed or out-of-order chunk is rejected and reports where to resume from.
	if got, err := c.WriteChunk("up.bin", 500, part2); !errors.Is(err, ErrConflict) || got != 1000 {
		t.Fatalf("out of order: %d %v", got, err)
	}
	if n, err = c.WriteChunk("up.bin", 1000, part2); err != nil || n != 1500 {
		t.Fatalf("chunk 2: %d %v", n, err)
	}
	b, _ := os.ReadFile(filepath.Join(home, "up.bin"))
	if len(b) != 1500 || b[0] != 'a' || b[1499] != 'b' {
		t.Fatalf("content: %d", len(b))
	}
	if n, _ = c.WriteChunk("up.bin", 0, []byte("restart")); n != 7 {
		t.Fatal("offset 0 restarts the upload")
	}
	if _, err := c.WriteChunk("up.bin", 0, make([]byte, MaxChunk+1)); !errors.Is(err, ErrTooBig) {
		t.Fatal("chunk limit")
	}
}

func TestDownloadRangeAndZipStream(t *testing.T) {
	_, c, home := setup(t)
	_ = os.WriteFile(filepath.Join(home, "f.txt"), []byte("0123456789"), 0o644)
	var buf bytes.Buffer
	if n, err := c.Download("f.txt", 4, &buf); err != nil || n != 6 || buf.String() != "456789" {
		t.Fatalf("range: %d %q %v", n, buf.String(), err)
	}
	if _, err := c.Download("nope", 0, &buf); !IsNotExist(err) {
		t.Fatal("missing")
	}
	_ = os.MkdirAll(filepath.Join(home, "site/css"), 0o755)
	_ = os.WriteFile(filepath.Join(home, "site/index.html"), []byte("<h1>hi</h1>"), 0o644)
	_ = os.WriteFile(filepath.Join(home, "site/css/a.css"), []byte("body{}"), 0o644)
	_ = os.Symlink("/etc", filepath.Join(home, "site/etc-link")) // must not be followed
	var zb bytes.Buffer
	if err := c.Zip("site", &zb); err != nil {
		t.Fatal(err)
	}
	zr, err := zip.NewReader(bytes.NewReader(zb.Bytes()), int64(zb.Len()))
	if err != nil {
		t.Fatal(err)
	}
	got := map[string]string{}
	for _, f := range zr.File {
		rc, _ := f.Open()
		b, _ := io.ReadAll(rc)
		_ = rc.Close()
		got[f.Name] = string(b)
	}
	if got["site/index.html"] != "<h1>hi</h1>" || got["site/css/a.css"] != "body{}" {
		t.Fatalf("zip: %v", got)
	}
	for name := range got {
		if strings.Contains(name, "etc-link") || strings.Contains(name, "passwd") {
			t.Fatalf("symlinks must not be followed: %s", name)
		}
	}
}

func TestIdleConnectionsAreReaped(t *testing.T) {
	m, c, _ := setup(t)
	if _, err := m.Get(c.ID); err != nil {
		t.Fatal(err)
	}
	m.now = func() time.Time { return time.Now().Add(IdleTTL + time.Minute) }
	if n := m.Reap(); n != 1 {
		t.Fatalf("reaped %d", n)
	}
	if _, err := m.Get(c.ID); !errors.Is(err, ErrNoConn) {
		t.Fatal("closed")
	}
}
