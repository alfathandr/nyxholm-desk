// Package sftpx is the gateway's SFTP engine: pooled connections, file operations, safe editing, resumable
// chunked upload, streaming download/zip, server-side transfers and port forwarding (blueprint §5.5, §5.8).
package sftpx

import (
	"archive/zip"
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"sort"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/google/uuid"
	"github.com/pkg/sftp"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx"
)

// Limits.
const (
	// MaxEditBytes is the largest file the in-browser editor opens (SFTP-07).
	MaxEditBytes = 5 << 20
	// IdleTTL closes connections nobody used.
	IdleTTL = 10 * time.Minute
	// MaxConns bounds open SFTP connections.
	MaxConns = 12
	// MaxChunk is the largest single upload chunk.
	MaxChunk = 8 << 20
)

// Errors mapped to stable client codes.
var (
	ErrNoConn   = errors.New("sftpx: connection not found")
	ErrConflict = errors.New("sftpx: file changed on the server")
	ErrTooBig   = errors.New("sftpx: file too large")
	ErrBadPath  = errors.New("sftpx: invalid path")
	ErrTooMany  = errors.New("sftpx: too many connections")
	ErrNotFile  = errors.New("sftpx: not a regular file")
)

// Entry is one directory entry (SFTP-03).
type Entry struct {
	Name       string `json:"name"`
	Path       string `json:"path"`
	Size       int64  `json:"size"`
	Mode       string `json:"mode"` // e.g. -rw-r--r--
	Perm       uint32 `json:"perm"` // 0755
	UID        uint32 `json:"uid"`
	GID        uint32 `json:"gid"`
	MTime      int64  `json:"mtime"` // unix seconds
	IsDir      bool   `json:"isDir"`
	IsLink     bool   `json:"isLink"`
	LinkTarget string `json:"linkTarget,omitempty"`
}

// Conn is one live SFTP connection (credentials exist only in memory).
type Conn struct {
	ID     string
	HostID string
	Label  string
	Home   string

	chain  *sshx.Chain
	client *sftp.Client
	mu     sync.Mutex
	last   time.Time
}

// Manager pools connections.
type Manager struct {
	SSH *sshx.Manager

	mu    sync.Mutex
	conns map[string]*Conn
	now   func() time.Time
}

// NewManager creates the pool.
func NewManager(ssh *sshx.Manager) *Manager {
	return &Manager{SSH: ssh, conns: map[string]*Conn{}, now: time.Now}
}

type quiet struct{}

func (quiet) HostKey(context.Context, int, string, string) (bool, error) { return false, nil }
func (quiet) Interactive(context.Context, string, string, []string, []bool) ([]string, error) {
	return nil, sshx.ErrAuthFailed
}
func (quiet) Changed(int, string, string) {}

// Open dials the chain (trusted host keys only) and starts the SFTP subsystem.
func (m *Manager) Open(ctx context.Context, hostID, label string, hops []sshx.Hop) (*Conn, error) {
	m.mu.Lock()
	n := len(m.conns)
	m.mu.Unlock()
	if n >= MaxConns {
		return nil, ErrTooMany
	}
	chain, err := sshx.Dial(ctx, hops, m.SSH.Policy, quiet{}, 15*time.Second)
	if err != nil {
		return nil, err
	}
	cl, err := sftp.NewClient(chain.Target(), sftp.MaxConcurrentRequestsPerFile(16))
	if err != nil {
		chain.Close()
		return nil, fmt.Errorf("%w: sftp subsystem unavailable", sshx.ErrAuthFailed)
	}
	home, _ := cl.Getwd()
	if home == "" {
		home = "/"
	}
	c := &Conn{ID: uuid.NewString(), HostID: hostID, Label: label, Home: home, chain: chain, client: cl, last: m.now()}
	m.mu.Lock()
	m.conns[c.ID] = c
	m.mu.Unlock()
	return c, nil
}

// Get returns a connection and marks it used.
func (m *Manager) Get(id string) (*Conn, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	c, ok := m.conns[id]
	if !ok {
		return nil, ErrNoConn
	}
	c.mu.Lock()
	c.last = m.now()
	c.mu.Unlock()
	return c, nil
}

// Close closes one connection.
func (m *Manager) Close(id string) {
	m.mu.Lock()
	c := m.conns[id]
	delete(m.conns, id)
	m.mu.Unlock()
	if c != nil {
		_ = c.client.Close()
		c.chain.Close()
	}
}

// CloseAll closes everything (shutdown).
func (m *Manager) CloseAll() {
	m.mu.Lock()
	ids := make([]string, 0, len(m.conns))
	for id := range m.conns {
		ids = append(ids, id)
	}
	m.mu.Unlock()
	for _, id := range ids {
		m.Close(id)
	}
}

// Reap closes idle connections; call periodically.
func (m *Manager) Reap() int {
	m.mu.Lock()
	var dead []string
	for id, c := range m.conns {
		c.mu.Lock()
		if m.now().Sub(c.last) > IdleTTL {
			dead = append(dead, id)
		}
		c.mu.Unlock()
	}
	m.mu.Unlock()
	for _, id := range dead {
		m.Close(id)
	}
	return len(dead)
}

// Run reaps every minute until ctx ends.
func (m *Manager) Run(ctx context.Context) {
	t := time.NewTicker(time.Minute)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			m.CloseAll()
			return
		case <-t.C:
			m.Reap()
		}
	}
}

// Clean validates a remote path: absolute after joining with home, no NUL, bounded length.
func (c *Conn) Clean(p string) (string, error) {
	if p == "" {
		return c.Home, nil
	}
	if strings.ContainsRune(p, 0) || len(p) > 4096 {
		return "", ErrBadPath
	}
	if !strings.HasPrefix(p, "/") {
		p = path.Join(c.Home, p)
	}
	return path.Clean(p), nil
}

func toEntry(dir string, fi fs.FileInfo, c *sftp.Client) Entry {
	e := Entry{Name: fi.Name(), Path: path.Join(dir, fi.Name()), Size: fi.Size(), Mode: fi.Mode().String(), Perm: uint32(fi.Mode().Perm()), MTime: fi.ModTime().Unix(), IsDir: fi.IsDir()} // #nosec G115 -- Perm() is 9 bits
	if st, ok := fi.Sys().(*sftp.FileStat); ok {
		e.UID, e.GID = st.UID, st.GID
	}
	if fi.Mode()&fs.ModeSymlink != 0 {
		e.IsLink = true
		if t, err := c.ReadLink(e.Path); err == nil {
			e.LinkTarget = t
		}
		if tf, err := c.Stat(e.Path); err == nil { // a link to a directory behaves like one
			e.IsDir = tf.IsDir()
			if !e.IsDir {
				e.Size = tf.Size()
			}
		}
	}
	return e
}

// List returns directory entries, directories first then by name (SFTP-03).
func (c *Conn) List(dir string) (string, []Entry, error) {
	p, err := c.Clean(dir)
	if err != nil {
		return "", nil, err
	}
	infos, err := c.client.ReadDir(p)
	if err != nil {
		return "", nil, err
	}
	out := make([]Entry, 0, len(infos))
	for _, fi := range infos {
		out = append(out, toEntry(p, fi, c.client))
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].IsDir != out[j].IsDir {
			return out[i].IsDir
		}
		return strings.ToLower(out[i].Name) < strings.ToLower(out[j].Name)
	})
	return p, out, nil
}

// Stat returns one entry.
func (c *Conn) Stat(p string) (Entry, error) {
	cp, err := c.Clean(p)
	if err != nil {
		return Entry{}, err
	}
	fi, err := c.client.Lstat(cp)
	if err != nil {
		return Entry{}, err
	}
	e := toEntry(path.Dir(cp), fi, c.client)
	e.Path = cp
	return e, nil
}

// Mkdir creates a directory (and parents when asked).
func (c *Conn) Mkdir(p string, parents bool) error {
	cp, err := c.Clean(p)
	if err != nil {
		return err
	}
	if parents {
		return c.client.MkdirAll(cp)
	}
	return c.client.Mkdir(cp)
}

// Rename moves a file or directory (also used for "move").
func (c *Conn) Rename(from, to string) error {
	a, err := c.Clean(from)
	if err != nil {
		return err
	}
	b, err := c.Clean(to)
	if err != nil {
		return err
	}
	if a == "/" || b == "/" {
		return ErrBadPath
	}
	if err := c.client.PosixRename(a, b); err != nil {
		return c.client.Rename(a, b)
	}
	return nil
}

// Remove deletes a file, or a directory (recursively when asked; SFTP-03).
func (c *Conn) Remove(p string, recursive bool) error {
	cp, err := c.Clean(p)
	if err != nil {
		return err
	}
	if cp == "/" || cp == c.Home {
		return ErrBadPath // never delete the root or the home directory
	}
	fi, err := c.client.Lstat(cp)
	if err != nil {
		return err
	}
	if !fi.IsDir() {
		return c.client.Remove(cp)
	}
	if recursive {
		return c.client.RemoveAll(cp)
	}
	return c.client.RemoveDirectory(cp)
}

// Chmod changes permission bits.
func (c *Conn) Chmod(p string, mode uint32) error {
	cp, err := c.Clean(p)
	if err != nil {
		return err
	}
	return c.client.Chmod(cp, fs.FileMode(mode&0o7777))
}

// Chown changes owner (if the server permits it).
func (c *Conn) Chown(p string, uid, gid int) error {
	cp, err := c.Clean(p)
	if err != nil {
		return err
	}
	return c.client.Chown(cp, uid, gid)
}

// Symlink creates link → target.
func (c *Conn) Symlink(target, link string) error {
	l, err := c.Clean(link)
	if err != nil {
		return err
	}
	if strings.ContainsRune(target, 0) {
		return ErrBadPath
	}
	return c.client.Symlink(target, l)
}

// FileInfo is the version stamp used for conflict detection (SFTP-07).
type FileInfo struct {
	Size  int64 `json:"size"`
	MTime int64 `json:"mtime"` // unix nanoseconds are not available over SFTP v3: seconds
}

// ReadFile reads a text-sized file with its version stamp.
func (c *Conn) ReadFile(p string, max int64) ([]byte, FileInfo, error) {
	cp, err := c.Clean(p)
	if err != nil {
		return nil, FileInfo{}, err
	}
	f, err := c.client.Open(cp)
	if err != nil {
		return nil, FileInfo{}, err
	}
	defer func() { _ = f.Close() }()
	fi, err := f.Stat()
	if err != nil {
		return nil, FileInfo{}, err
	}
	if !fi.Mode().IsRegular() {
		return nil, FileInfo{}, ErrNotFile
	}
	if fi.Size() > max {
		return nil, FileInfo{}, ErrTooBig
	}
	b, err := io.ReadAll(io.LimitReader(f, max+1))
	if err != nil {
		return nil, FileInfo{}, err
	}
	if int64(len(b)) > max {
		return nil, FileInfo{}, ErrTooBig
	}
	return b, FileInfo{Size: fi.Size(), MTime: fi.ModTime().Unix()}, nil
}

// WriteFile saves an edited file. If expect is set and the server's file no longer matches (size or mtime), it
// returns ErrConflict and writes nothing. The write goes to a temporary sibling and is renamed over the original
// so a failed save never truncates the file; permissions are preserved.
func (c *Conn) WriteFile(p string, data []byte, expect *FileInfo) (FileInfo, error) {
	cp, err := c.Clean(p)
	if err != nil {
		return FileInfo{}, err
	}
	if int64(len(data)) > MaxEditBytes {
		return FileInfo{}, ErrTooBig
	}
	var mode fs.FileMode = 0o644
	if fi, err := c.client.Stat(cp); err == nil {
		if !fi.Mode().IsRegular() {
			return FileInfo{}, ErrNotFile
		}
		mode = fi.Mode().Perm()
		if expect != nil && (fi.Size() != expect.Size || fi.ModTime().Unix() != expect.MTime) {
			return FileInfo{}, ErrConflict
		}
	} else if expect != nil && errors.Is(err, os.ErrNotExist) {
		return FileInfo{}, ErrConflict // deleted meanwhile
	}
	tmp := fmt.Sprintf("%s.nyx-%s.tmp", cp, uuid.NewString()[:8])
	f, err := c.client.OpenFile(tmp, os.O_WRONLY|os.O_CREATE|os.O_EXCL)
	if err != nil {
		return FileInfo{}, err
	}
	if _, err := f.Write(data); err != nil {
		_ = f.Close()
		_ = c.client.Remove(tmp)
		return FileInfo{}, err
	}
	if err := f.Close(); err != nil {
		_ = c.client.Remove(tmp)
		return FileInfo{}, err
	}
	_ = c.client.Chmod(tmp, mode)
	if err := c.client.PosixRename(tmp, cp); err != nil {
		if err2 := c.client.Rename(tmp, cp); err2 != nil {
			_ = c.client.Remove(tmp)
			return FileInfo{}, err2
		}
	}
	fi, err := c.client.Stat(cp)
	if err != nil {
		return FileInfo{}, err
	}
	return FileInfo{Size: fi.Size(), MTime: fi.ModTime().Unix()}, nil
}

// WriteChunk writes data at offset into a partial upload file (SFTP-06: chunked, resumable). The file is created
// on the first chunk; offset must equal the current size or be 0 (restart), so a replayed chunk cannot corrupt it.
func (c *Conn) WriteChunk(p string, offset int64, data []byte) (int64, error) {
	cp, err := c.Clean(p)
	if err != nil {
		return 0, err
	}
	if len(data) > MaxChunk || offset < 0 {
		return 0, ErrTooBig
	}
	flags := os.O_WRONLY | os.O_CREATE
	if offset == 0 {
		flags |= os.O_TRUNC
	}
	f, err := c.client.OpenFile(cp, flags)
	if err != nil {
		return 0, err
	}
	defer func() { _ = f.Close() }()
	if offset > 0 {
		fi, err := f.Stat()
		if err != nil {
			return 0, err
		}
		if fi.Size() != offset {
			return fi.Size(), fmt.Errorf("%w: expected offset %d", ErrConflict, fi.Size())
		}
	}
	if _, err := f.WriteAt(data, offset); err != nil {
		return 0, err
	}
	return offset + int64(len(data)), nil
}

// Download streams a file (or a range) to w (SFTP-02 download).
func (c *Conn) Download(p string, from int64, w io.Writer) (int64, error) {
	cp, err := c.Clean(p)
	if err != nil {
		return 0, err
	}
	f, err := c.client.Open(cp)
	if err != nil {
		return 0, err
	}
	defer func() { _ = f.Close() }()
	fi, err := f.Stat()
	if err != nil {
		return 0, err
	}
	if !fi.Mode().IsRegular() {
		return 0, ErrNotFile
	}
	if _, err := f.Seek(from, io.SeekStart); err != nil {
		return 0, err
	}
	return io.Copy(w, f)
}

// Size returns a regular file's size and mtime.
func (c *Conn) Size(p string) (int64, int64, error) {
	cp, err := c.Clean(p)
	if err != nil {
		return 0, 0, err
	}
	fi, err := c.client.Stat(cp)
	if err != nil {
		return 0, 0, err
	}
	if !fi.Mode().IsRegular() {
		return 0, 0, ErrNotFile
	}
	return fi.Size(), fi.ModTime().Unix(), nil
}

// Zip streams a directory as a zip archive without buffering it (SFTP-06).
func (c *Conn) Zip(dir string, w io.Writer) error {
	root, err := c.Clean(dir)
	if err != nil {
		return err
	}
	zw := zip.NewWriter(w)
	walker := c.client.Walk(root)
	base := path.Base(root)
	for walker.Step() {
		if err := walker.Err(); err != nil {
			continue
		}
		p := walker.Path()
		fi := walker.Stat()
		rel := strings.TrimPrefix(strings.TrimPrefix(p, root), "/")
		name := path.Join(base, rel)
		if fi.Mode()&fs.ModeSymlink != 0 {
			continue // links are not followed: no escaping the folder, no loops
		}
		if fi.IsDir() {
			if rel != "" {
				if _, err := zw.Create(name + "/"); err != nil {
					return err
				}
			}
			continue
		}
		if !fi.Mode().IsRegular() {
			continue
		}
		hdr := &zip.FileHeader{Name: name, Method: zip.Deflate, Modified: fi.ModTime()}
		hdr.SetMode(fi.Mode().Perm())
		fw, err := zw.CreateHeader(hdr)
		if err != nil {
			return err
		}
		f, err := c.client.Open(p)
		if err != nil {
			continue
		}
		_, cerr := io.Copy(fw, f)
		_ = f.Close()
		if cerr != nil {
			return cerr
		}
	}
	return zw.Close()
}

// IsNotExist reports a missing path.
func IsNotExist(err error) bool { return errors.Is(err, os.ErrNotExist) }

// IsPermission reports a permission error.
func IsPermission(err error) bool {
	return errors.Is(err, os.ErrPermission) || errors.Is(err, syscall.EACCES)
}
