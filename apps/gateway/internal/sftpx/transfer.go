package sftpx

import (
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
	"sync/atomic"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/objstore"
)

// Transfer states (SFTP-05).
const (
	StateQueued   = "queued"
	StateRunning  = "running"
	StatePaused   = "paused"
	StateDone     = "done"
	StateFailed   = "failed"
	StateCanceled = "canceled"
)

// DefaultParallel is the number of simultaneous transfers (SFTP-05, configurable).
const DefaultParallel = 3

// R2Prefix confines R2 endpoints to a sub-tree of the gateway bucket (never the vault backups or recordings).
const R2Prefix = "files/"

// Endpoint is one side of a server-side transfer: a host (via a pooled connection) or the R2 bucket.
type Endpoint struct {
	Kind   string `json:"kind"` // host | r2
	ConnID string `json:"connId,omitempty"`
	Path   string `json:"path"`
}

// Transfer is a queued or running copy (file or directory).
type Transfer struct {
	ID      string   `json:"id"`
	Src     Endpoint `json:"src"`
	Dst     Endpoint `json:"dst"`
	State   string   `json:"state"`
	Bytes   int64    `json:"bytes"`
	Total   int64    `json:"total"`
	Files   int      `json:"files"`
	Speed   float64  `json:"speed"` // bytes/s over the last few seconds
	ETA     int64    `json:"eta"`   // seconds, -1 unknown
	Error   string   `json:"error,omitempty"`
	Created int64    `json:"created"`
	Name    string   `json:"name"`
}

// job is the engine's mutable record of a Transfer (not copyable: it holds locks and counters).
type job struct {
	Transfer
	done    atomic.Int64
	cancel  context.CancelFunc
	pausing atomic.Bool
	mu      sync.Mutex
	samples []sample
}

type sample struct {
	t time.Time
	n int64
}

type fileItem struct {
	rel   string
	size  int64
	mtime int64
}

// Engine runs transfers with a concurrency limit.
type Engine struct {
	Conns *Manager
	R2    objstore.Store

	mu      sync.Mutex
	list    map[string]*job
	order   []string
	max     int
	running int
	root    context.Context
	wg      sync.WaitGroup
	now     func() time.Time
}

// NewEngine creates the engine. R2 may be nil (R2 endpoints are then refused).
func NewEngine(c *Manager, r2 objstore.Store) *Engine {
	return &Engine{Conns: c, R2: r2, list: map[string]*job{}, max: DefaultParallel, root: context.Background(), now: time.Now}
}

// SetParallel changes the concurrency limit (1..8).
func (e *Engine) SetParallel(n int) {
	e.mu.Lock()
	e.max = min(max(n, 1), 8)
	e.mu.Unlock()
	e.pump()
}

// Start binds the engine's lifetime to ctx.
func (e *Engine) Start(ctx context.Context) { e.root = ctx }

// Wait blocks until running transfers end (tests, shutdown).
func (e *Engine) Wait() { e.wg.Wait() }

// ErrBadEndpoint is returned for invalid endpoints.
var ErrBadEndpoint = errors.New("sftpx: invalid transfer endpoint")

func (e *Engine) validate(ep Endpoint) error {
	switch ep.Kind {
	case "host":
		if _, err := e.Conns.Get(ep.ConnID); err != nil {
			return err
		}
	case "r2":
		if e.R2 == nil {
			return ErrBadEndpoint
		}
		if strings.Contains(ep.Path, "..") || strings.ContainsRune(ep.Path, 0) {
			return ErrBadEndpoint
		}
	default:
		return ErrBadEndpoint
	}
	return nil
}

// Add queues a transfer.
func (e *Engine) Add(src, dst Endpoint) (Transfer, error) {
	if err := e.validate(src); err != nil {
		return Transfer{}, err
	}
	if err := e.validate(dst); err != nil {
		return Transfer{}, err
	}
	if src.Kind == "r2" && dst.Kind == "r2" {
		return Transfer{}, ErrBadEndpoint
	}
	t := &job{Transfer: Transfer{ID: uuid.NewString(), Src: src, Dst: dst, State: StateQueued, ETA: -1, Created: e.now().Unix(), Name: path.Base(strings.TrimSuffix(src.Path, "/"))}}
	e.mu.Lock()
	e.list[t.ID] = t
	e.order = append(e.order, t.ID)
	e.mu.Unlock()
	snap := t.Transfer // copy before the worker can touch the job
	e.pump()
	return snap, nil
}

func (e *Engine) pump() {
	e.mu.Lock()
	defer e.mu.Unlock()
	for _, id := range e.order {
		if e.running >= e.max {
			return
		}
		t := e.list[id]
		t.mu.Lock()
		if t.State != StateQueued {
			t.mu.Unlock()
			continue
		}
		t.State = StateRunning
		ctx, cancel := context.WithCancel(e.root)
		t.cancel = cancel
		t.pausing.Store(false)
		t.mu.Unlock()
		e.running++
		e.wg.Add(1)
		go func() {
			defer e.wg.Done()
			err := e.run(ctx, t)
			cancel()
			e.finish(t, err)
		}()
	}
}

func (e *Engine) finish(t *job, err error) {
	t.mu.Lock()
	switch {
	case err == nil:
		t.State = StateDone
		t.Bytes = t.done.Load()
	case t.pausing.Load():
		t.State = StatePaused
	case errors.Is(err, context.Canceled):
		t.State = StateCanceled
	default:
		t.State, t.Error = StateFailed, errMessage(err)
	}
	t.Speed, t.ETA = 0, -1
	t.mu.Unlock()
	e.mu.Lock()
	e.running--
	e.mu.Unlock()
	e.pump()
}

func errMessage(err error) string {
	switch {
	case IsNotExist(err):
		return "not_found"
	case IsPermission(err):
		return "permission_denied"
	case errors.Is(err, ErrNoConn):
		return "connection_closed"
	}
	return "transfer_failed"
}

// Pause stops a running transfer but keeps its partial data so Resume continues from there.
func (e *Engine) Pause(id string) bool {
	t := e.get(id)
	if t == nil {
		return false
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.State != StateRunning {
		return false
	}
	t.pausing.Store(true)
	t.cancel()
	return true
}

// Resume re-queues a paused, failed or canceled transfer (SFTP-05: pause/resume, retry failed).
func (e *Engine) Resume(id string) bool {
	t := e.get(id)
	if t == nil {
		return false
	}
	t.mu.Lock()
	ok := t.State == StatePaused || t.State == StateFailed || t.State == StateCanceled
	if ok {
		t.State, t.Error = StateQueued, ""
	}
	t.mu.Unlock()
	if ok {
		e.pump()
	}
	return ok
}

// Cancel stops a transfer for good (partial data is left in place).
func (e *Engine) Cancel(id string) bool {
	t := e.get(id)
	if t == nil {
		return false
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	switch t.State {
	case StateRunning:
		t.cancel()
	case StateQueued, StatePaused:
		t.State = StateCanceled
	default:
		return false
	}
	return true
}

// Remove forgets a finished transfer.
func (e *Engine) Remove(id string) bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	t := e.list[id]
	if t == nil || t.State == StateRunning {
		return false
	}
	delete(e.list, id)
	for i, x := range e.order {
		if x == id {
			e.order = append(e.order[:i], e.order[i+1:]...)
			break
		}
	}
	return true
}

func (e *Engine) get(id string) *job {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.list[id]
}

// Snapshot returns the transfers with fresh speed and ETA.
func (e *Engine) Snapshot() []Transfer {
	e.mu.Lock()
	ids := append([]string(nil), e.order...)
	e.mu.Unlock()
	out := make([]Transfer, 0, len(ids))
	now := e.now()
	for _, id := range ids {
		t := e.get(id)
		if t == nil {
			continue
		}
		t.mu.Lock()
		cur := t.done.Load()
		if t.State == StateRunning {
			t.samples = append(t.samples, sample{now, cur})
			for len(t.samples) > 1 && now.Sub(t.samples[0].t) > 5*time.Second {
				t.samples = t.samples[1:]
			}
			if len(t.samples) >= 2 {
				a, b := t.samples[0], t.samples[len(t.samples)-1]
				if dt := b.t.Sub(a.t).Seconds(); dt > 0 {
					t.Speed = float64(b.n-a.n) / dt
				}
			}
			t.ETA = -1
			if t.Speed > 1 && t.Total > cur {
				t.ETA = int64(float64(t.Total-cur) / t.Speed)
			}
			t.Bytes = cur
		}
		c := t.Transfer
		t.mu.Unlock()
		out = append(out, c)
	}
	return out
}

// ---- endpoint adapters ------------------------------------------------------------------------

func (e *Engine) r2Key(p string) string { return R2Prefix + strings.TrimPrefix(path.Clean("/"+p), "/") }

// walk lists files under root (a single file yields itself with rel "").
func (e *Engine) walk(ctx context.Context, ep Endpoint) ([]fileItem, error) {
	if ep.Kind == "r2" {
		key := e.r2Key(ep.Path)
		objs, err := e.R2.List(ctx, key)
		if err != nil {
			return nil, err
		}
		var out []fileItem
		for _, o := range objs {
			if o.Key == key {
				out = append(out, fileItem{rel: "", size: o.Size, mtime: o.Modified.Unix()})
			} else if strings.HasPrefix(o.Key, key+"/") {
				out = append(out, fileItem{rel: strings.TrimPrefix(o.Key, key+"/"), size: o.Size, mtime: o.Modified.Unix()})
			}
		}
		if len(out) == 0 {
			return nil, os.ErrNotExist
		}
		return out, nil
	}
	c, err := e.Conns.Get(ep.ConnID)
	if err != nil {
		return nil, err
	}
	root, err := c.Clean(ep.Path)
	if err != nil {
		return nil, err
	}
	fi, err := c.client.Lstat(root)
	if err != nil {
		return nil, err
	}
	if fi.Mode().IsRegular() {
		return []fileItem{{rel: "", size: fi.Size(), mtime: fi.ModTime().Unix()}}, nil
	}
	var out []fileItem
	w := c.client.Walk(root)
	for w.Step() {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if w.Err() != nil {
			continue
		}
		st := w.Stat()
		if !st.Mode().IsRegular() { // directories are created on demand; links and devices are skipped
			continue
		}
		out = append(out, fileItem{rel: strings.TrimPrefix(strings.TrimPrefix(w.Path(), root), "/"), size: st.Size(), mtime: st.ModTime().Unix()})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].rel < out[j].rel })
	return out, nil
}

func (e *Engine) open(ctx context.Context, ep Endpoint, rel string, offset int64) (io.ReadCloser, error) {
	if ep.Kind == "r2" {
		key := e.r2Key(path.Join(ep.Path, rel))
		r, _, err := e.R2.GetStream(ctx, key, offset)
		return r, err
	}
	c, err := e.Conns.Get(ep.ConnID)
	if err != nil {
		return nil, err
	}
	p, err := c.Clean(path.Join(ep.Path, rel))
	if err != nil {
		return nil, err
	}
	f, err := c.client.Open(p)
	if err != nil {
		return nil, err
	}
	if offset > 0 {
		if _, err := f.Seek(offset, io.SeekStart); err != nil {
			_ = f.Close()
			return nil, err
		}
	}
	return f, nil
}

// existing returns how many bytes of the destination file already exist (resume point).
func (e *Engine) existing(ep Endpoint, rel string) int64 {
	if ep.Kind == "r2" {
		return 0 // multipart uploads restart from zero
	}
	c, err := e.Conns.Get(ep.ConnID)
	if err != nil {
		return 0
	}
	p, err := c.Clean(path.Join(ep.Path, rel))
	if err != nil {
		return 0
	}
	// Only a ".nyx-part" file left by an interrupted copy of THIS transfer can be resumed; a finished file of the same
	// name may be an older version and must be overwritten, not appended to.
	if fi, err := c.client.Stat(p + PartSuffix); err == nil && fi.Mode().IsRegular() {
		return fi.Size()
	}
	return 0
}

// PartSuffix marks files being written by the transfer engine.
const PartSuffix = ".nyx-part"

// finalize moves a completed partial file over the destination.
func (e *Engine) finalize(ep Endpoint, rel string) error {
	if ep.Kind != "host" {
		return nil
	}
	c, err := e.Conns.Get(ep.ConnID)
	if err != nil {
		return err
	}
	p, err := c.Clean(path.Join(ep.Path, rel))
	if err != nil {
		return err
	}
	if err := c.client.PosixRename(p+PartSuffix, p); err != nil {
		return c.client.Rename(p+PartSuffix, p)
	}
	return nil
}

func (e *Engine) create(ctx context.Context, ep Endpoint, rel string, offset int64, src io.Reader, counter *atomic.Int64) error {
	cr := &countReader{r: src, c: counter, ctx: ctx}
	if ep.Kind == "r2" {
		return e.R2.PutStream(ctx, e.r2Key(path.Join(ep.Path, rel)), cr)
	}
	c, err := e.Conns.Get(ep.ConnID)
	if err != nil {
		return err
	}
	p, err := c.Clean(path.Join(ep.Path, rel))
	if err != nil {
		return err
	}
	if err := c.client.MkdirAll(path.Dir(p)); err != nil {
		return err
	}
	flags := os.O_WRONLY | os.O_CREATE
	if offset == 0 {
		flags |= os.O_TRUNC
	}
	f, err := c.client.OpenFile(p+PartSuffix, flags)
	if err != nil {
		return err
	}
	if offset > 0 {
		if _, err := f.Seek(offset, io.SeekStart); err != nil {
			_ = f.Close()
			return err
		}
	}
	_, err = f.ReadFrom(cr) // the sftp client pipelines writes
	cerr := f.Close()
	if err != nil {
		return err
	}
	return cerr
}

type countReader struct {
	r   io.Reader
	c   *atomic.Int64
	ctx context.Context
}

func (r *countReader) Read(p []byte) (int, error) {
	if err := r.ctx.Err(); err != nil {
		return 0, err
	}
	n, err := r.r.Read(p)
	r.c.Add(int64(n))
	return n, err
}

// run copies every file, resuming partially copied host destinations by size.
func (e *Engine) run(ctx context.Context, t *job) error {
	items, err := e.walk(ctx, t.Src)
	if err != nil {
		return err
	}
	var total int64
	for _, it := range items {
		total += it.size
	}
	t.mu.Lock()
	t.Total, t.Files = total, len(items)
	t.mu.Unlock()
	t.done.Store(0)
	for _, it := range items {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		off := e.existing(t.Dst, it.rel)
		if off > it.size { // destination is larger than the source: it is not a partial copy
			off = 0
		}
		if off == it.size && it.size > 0 {
			t.done.Add(it.size) // the interrupted copy had actually finished: just publish it
			if err := e.finalize(t.Dst, it.rel); err != nil {
				return err
			}
			continue
		}
		t.done.Add(off)
		rc, err := e.open(ctx, t.Src, it.rel, off)
		if err != nil {
			return err
		}
		err = e.create(ctx, t.Dst, it.rel, off, rc, &t.done)
		_ = rc.Close()
		if err != nil {
			return err
		}
		if err := e.finalize(t.Dst, it.rel); err != nil {
			return err
		}
	}
	return nil
}

// ---- one-way sync (SFTP-09) -------------------------------------------------------------------

// SyncAction is one planned change.
type SyncAction struct {
	Op   string `json:"op"` // copy | update | delete
	Path string `json:"path"`
	Size int64  `json:"size"`
}

// Plan compares src and dst trees (dry run). With deleteExtra, files only present in dst are planned for deletion.
func (e *Engine) Plan(ctx context.Context, src, dst Endpoint, deleteExtra bool) ([]SyncAction, error) {
	if err := e.validate(src); err != nil {
		return nil, err
	}
	if err := e.validate(dst); err != nil {
		return nil, err
	}
	s, err := e.walk(ctx, src)
	if err != nil {
		return nil, err
	}
	d, err := e.walk(ctx, dst)
	if err != nil && !IsNotExist(err) {
		return nil, err
	}
	have := map[string]fileItem{}
	for _, f := range d {
		have[f.rel] = f
	}
	var plan []SyncAction
	seen := map[string]bool{}
	for _, f := range s {
		seen[f.rel] = true
		cur, ok := have[f.rel]
		switch {
		case !ok:
			plan = append(plan, SyncAction{Op: "copy", Path: f.rel, Size: f.size})
		case cur.size != f.size || f.mtime > cur.mtime+1:
			plan = append(plan, SyncAction{Op: "update", Path: f.rel, Size: f.size})
		}
	}
	if deleteExtra {
		for rel, f := range have {
			if !seen[rel] {
				plan = append(plan, SyncAction{Op: "delete", Path: rel, Size: f.size})
			}
		}
	}
	sort.Slice(plan, func(i, j int) bool { return plan[i].Path < plan[j].Path })
	return plan, nil
}

// ApplyDeletes removes the planned deletions on a host destination (R2 deletes are not offered).
func (e *Engine) ApplyDeletes(dst Endpoint, plan []SyncAction) (int, error) {
	if dst.Kind != "host" {
		return 0, ErrBadEndpoint
	}
	c, err := e.Conns.Get(dst.ConnID)
	if err != nil {
		return 0, err
	}
	root, err := c.Clean(dst.Path)
	if err != nil {
		return 0, err
	}
	n := 0
	for _, a := range plan {
		if a.Op != "delete" {
			continue
		}
		p, err := c.Clean(path.Join(root, a.Path))
		if err != nil || !strings.HasPrefix(p, strings.TrimSuffix(root, "/")+"/") { // never leave the synced folder
			continue
		}
		if err := c.client.Remove(p); err == nil {
			n++
		}
	}
	return n, nil
}

// CopyPlanned queues one transfer per file of the plan (copies and updates).
func (e *Engine) CopyPlanned(src, dst Endpoint, plan []SyncAction) ([]Transfer, error) {
	var out []Transfer
	for _, a := range plan {
		if a.Op == "delete" {
			continue
		}
		s := Endpoint{Kind: src.Kind, ConnID: src.ConnID, Path: path.Join(src.Path, a.Path)}
		d := Endpoint{Kind: dst.Kind, ConnID: dst.ConnID, Path: path.Join(dst.Path, a.Path)}
		t, err := e.Add(s, d)
		if err != nil {
			return out, fmt.Errorf("queue %s: %w", a.Path, err)
		}
		out = append(out, t)
	}
	return out, nil
}

var _ = fs.ModeDir

// ListR2 lists the immediate children of path under the files/ prefix (the R2 pane of the file manager).
func (e *Engine) ListR2(ctx context.Context, p string) ([]Entry, error) {
	if e.R2 == nil {
		return nil, ErrBadEndpoint
	}
	if strings.Contains(p, "..") || strings.ContainsRune(p, 0) {
		return nil, ErrBadEndpoint
	}
	base := R2Prefix + strings.Trim(path.Clean("/"+p), "/")
	if !strings.HasSuffix(base, "/") {
		base += "/"
	}
	objs, err := e.R2.List(ctx, base)
	if err != nil {
		return nil, err
	}
	dirs := map[string]bool{}
	var out []Entry
	for _, o := range objs {
		rest := strings.TrimPrefix(o.Key, base)
		if rest == "" {
			continue
		}
		name, tail, nested := strings.Cut(rest, "/")
		full := "/" + strings.TrimPrefix(base, R2Prefix) + name
		if nested && tail != "" || nested {
			if !dirs[name] {
				dirs[name] = true
				out = append(out, Entry{Name: name, Path: full, IsDir: true, Mode: "drwxr-xr-x", MTime: o.Modified.Unix()})
			}
			continue
		}
		out = append(out, Entry{Name: name, Path: full, Size: o.Size, Mode: "-rw-r--r--", MTime: o.Modified.Unix()})
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].IsDir != out[j].IsDir {
			return out[i].IsDir
		}
		return strings.ToLower(out[i].Name) < strings.ToLower(out[j].Name)
	})
	return out, nil
}
