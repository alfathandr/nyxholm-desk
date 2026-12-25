package vaultsvc

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"strconv"
	"sync"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/drive"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/objstore"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

// memDrive is an in-memory drive.Client with versioned content.
type memDrive struct {
	mu      sync.Mutex
	data    []byte
	version int64
	exists  bool
	failErr error
	calls   int
}

func (m *memDrive) Find(context.Context) (*drive.File, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.calls++
	if m.failErr != nil {
		return nil, m.failErr
	}
	if !m.exists {
		return nil, drive.ErrNotFound
	}
	return &drive.File{ID: "f1", Version: m.version, Size: int64(len(m.data))}, nil
}
func (m *memDrive) Download(context.Context, string) ([]byte, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	return bytes.Clone(m.data), nil
}
func (m *memDrive) Create(_ context.Context, d []byte) (*drive.File, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.data, m.version, m.exists = bytes.Clone(d), 1, true
	return &drive.File{ID: "f1", Version: 1}, nil
}
func (m *memDrive) Update(_ context.Context, _ string, d []byte) (*drive.File, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.data, m.version = bytes.Clone(d), m.version+1
	return &drive.File{ID: "f1", Version: m.version}, nil
}

func (m *memDrive) FindNamed(context.Context, string) (*drive.File, error) {
	return nil, drive.ErrNotFound
}
func (m *memDrive) CreateNamed(context.Context, string, []byte) (*drive.File, error) {
	return nil, errors.New("unused")
}

func (m *memDrive) Delete(context.Context, string) error { return errors.New("unused") }

type fakeSource struct {
	d       *memDrive
	linked  bool
	revoked bool
}

func (f *fakeSource) Drive(context.Context) (drive.Client, error) {
	if !f.linked {
		return nil, ErrNotLinked
	}
	return f.d, nil
}
func (f *fakeSource) MarkRevoked(context.Context) { f.revoked = true }

func bundle(tag string) []byte { return append([]byte("NYXV\x01"), []byte("....."+tag)...) }

func newSvc(t *testing.T, withR2 bool) (*Service, *fakeSource, *objstore.Memory) {
	t.Helper()
	st, err := store.Open(context.Background(), t.TempDir()+"/v.db")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	src := &fakeSource{d: &memDrive{}, linked: true}
	var r2 *objstore.Memory
	var store objstore.Store
	if withR2 {
		r2 = objstore.NewMemory()
		store = r2
	}
	return New(src, store, st), src, r2
}

func TestFirstWriteThenConditionalUpdates(t *testing.T) {
	s, _, _ := newSvc(t, false)
	ctx := context.Background()
	if _, _, err := s.Get(ctx); !errors.Is(err, ErrNotFound) {
		t.Fatalf("empty: %v", err)
	}
	if s.Initialized(ctx) {
		t.Fatal("not initialized yet")
	}
	etag, err := s.Put(ctx, bundle("1"), "", true)
	if err != nil || etag != `"1"` {
		t.Fatalf("first write: %q %v", etag, err)
	}
	if !s.Initialized(ctx) {
		t.Fatal("initialized after first write")
	}
	// First-write precondition must fail once it exists.
	if _, err := s.Put(ctx, bundle("x"), "", true); !errors.Is(err, ErrConflict) {
		t.Fatalf("If-None-Match on existing: %v", err)
	}
	etag2, err := s.Put(ctx, bundle("2"), etag, false)
	if err != nil || etag2 != `"2"` {
		t.Fatalf("update: %q %v", etag2, err)
	}
	// Stale If-Match = 412 equivalent; the stored data must be untouched.
	if _, err := s.Put(ctx, bundle("stale"), etag, false); !errors.Is(err, ErrConflict) {
		t.Fatalf("stale: %v", err)
	}
	data, got, err := s.Get(ctx)
	if err != nil || got != `"2"` || !bytes.HasSuffix(data, []byte("2")) {
		t.Fatalf("get: %q %q %v", data, got, err)
	}
}

func TestPutValidationAndPreconditions(t *testing.T) {
	s, _, _ := newSvc(t, false)
	ctx := context.Background()
	for name, b := range map[string][]byte{"empty": nil, "bad magic": []byte("XXXX\x01......"), "bad version": []byte("NYXV\x02......"), "short": []byte("NYXV\x01")} {
		if _, err := s.Put(ctx, b, "", true); !errors.Is(err, ErrInvalid) {
			t.Errorf("%s: %v", name, err)
		}
	}
	if _, err := s.Put(ctx, bundle("1"), "", false); !errors.Is(err, ErrPrecond) {
		t.Fatalf("no precondition: %v", err)
	}
	if _, err := s.Put(ctx, bundle("1"), `"3"`, false); !errors.Is(err, ErrConflict) {
		t.Fatalf("If-Match on a missing file: %v", err)
	}
	huge := append([]byte("NYXV\x01"), make([]byte, drive.MaxBundleBytes)...)
	if _, err := s.Put(ctx, huge, "", true); !errors.Is(err, ErrInvalid) {
		t.Fatal("oversized bundle must be rejected")
	}
}

func TestConcurrentWritersCannotBothWin(t *testing.T) {
	s, _, _ := newSvc(t, false)
	ctx := context.Background()
	etag, _ := s.Put(ctx, bundle("0"), "", true)
	var wg sync.WaitGroup
	results := make([]error, 8)
	for i := range results {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			_, results[i] = s.Put(ctx, bundle(strconv.Itoa(i)), etag, false)
		}(i)
	}
	wg.Wait()
	wins := 0
	for _, e := range results {
		if e == nil {
			wins++
		}
	}
	if wins != 1 {
		t.Fatalf("exactly one writer may succeed with the same If-Match, got %d", wins)
	}
}

func TestNotLinkedAndRevokedGrant(t *testing.T) {
	s, src, _ := newSvc(t, false)
	ctx := context.Background()
	src.linked = false
	if _, _, err := s.Get(ctx); !errors.Is(err, ErrNotLinked) {
		t.Fatalf("get: %v", err)
	}
	if _, err := s.Put(ctx, bundle("1"), "", true); !errors.Is(err, ErrNotLinked) {
		t.Fatalf("put: %v", err)
	}
	if s.Initialized(ctx) {
		t.Fatal("unlinked is never initialized")
	}
	src.linked = true
	src.d.failErr = drive.ErrUnauthorized
	if _, _, err := s.Get(ctx); !errors.Is(err, ErrReconnect) || !src.revoked {
		t.Fatalf("revoked grant must map to ErrReconnect and mark the integration: %v revoked=%v", err, src.revoked)
	}
	src.d.failErr = errors.New("boom")
	if _, _, err := s.Get(ctx); err == nil || errors.Is(err, ErrReconnect) {
		t.Fatal("other errors pass through")
	}
}

func TestBackupDailyMonthlyAndSkipWhenUnchanged(t *testing.T) {
	s, _, r2 := newSvc(t, true)
	ctx := context.Background()
	fixed := time.Date(2026, 11, 16, 20, 0, 0, 0, time.UTC) // 03:00 WIB on the 17th
	s.now = func() time.Time { return fixed }
	if _, _, err := s.Backup(ctx, false); !errors.Is(err, ErrNotFound) {
		t.Fatalf("nothing to back up: %v", err)
	}
	_, _ = s.Put(ctx, bundle("A"), "", true)

	b, did, err := s.Backup(ctx, false)
	if err != nil || !did || b.Key != "2026-11-17" {
		t.Fatalf("first backup: %+v did=%v %v", b, did, err)
	}
	if d, _ := r2.Get(ctx, "vault/2026-11-17.enc"); !bytes.HasSuffix(d, []byte("A")) {
		t.Fatal("daily object must hold the ciphertext")
	}
	if _, err := r2.Get(ctx, "vault/2026-11.enc"); err != nil {
		t.Fatal("monthly object must be created when absent")
	}
	if _, did, _ := s.Backup(ctx, false); did {
		t.Fatal("unchanged vault must not be re-uploaded")
	}
	et, _ := s.Put(ctx, bundle("B"), `"1"`, false)
	_ = et
	if _, did, _ := s.Backup(ctx, false); !did {
		t.Fatal("a changed vault must be backed up")
	}
	if d, _ := r2.Get(ctx, "vault/2026-11-17.enc"); !bytes.HasSuffix(d, []byte("B")) {
		t.Fatal("daily object holds the latest of the day")
	}
	if m, _ := r2.Get(ctx, "vault/2026-11.enc"); !bytes.HasSuffix(m, []byte("A")) {
		t.Fatal("monthly snapshot is kept from the first backup of the month")
	}
	if _, did, _ := s.Backup(ctx, true); !did {
		t.Fatal("force must upload anyway")
	}
}

func TestBackupErrors(t *testing.T) {
	s, _, _ := newSvc(t, false)
	ctx := context.Background()
	if _, _, err := s.Backup(ctx, false); !errors.Is(err, ErrNoBackup) {
		t.Fatal("no R2 configured")
	}
	if _, err := s.ListBackups(ctx); !errors.Is(err, ErrNoBackup) {
		t.Fatal("list without R2")
	}
	if _, err := s.GetBackup(ctx, "2026-11-17"); !errors.Is(err, ErrNoBackup) {
		t.Fatal("get without R2")
	}
	s2, _, r2 := newSvc(t, true)
	_, _ = s2.Put(ctx, bundle("A"), "", true)
	r2.FailPut = true
	if _, _, err := s2.Backup(ctx, true); err == nil {
		t.Fatal("R2 failure must surface")
	}
}

func TestListAndGetBackups(t *testing.T) {
	s, _, r2 := newSvc(t, true)
	ctx := context.Background()
	_ = r2.Put(ctx, "vault/2026-11-15.enc", bundle("1"))
	_ = r2.Put(ctx, "vault/2026-11-16.enc", bundle("2"))
	_ = r2.Put(ctx, "vault/2026-10.enc", bundle("3"))
	_ = r2.Put(ctx, "vault/junk.txt", []byte("x"))
	_ = r2.Put(ctx, "audit/2026-11.jsonl", []byte("x"))
	list, err := s.ListBackups(ctx)
	if err != nil || len(list) != 3 || list[0].Key != "2026-11-16" || list[2].Key != "2026-10" {
		t.Fatalf("list newest first, only valid keys: %+v %v", list, err)
	}
	if d, err := s.GetBackup(ctx, "2026-10"); err != nil || !bytes.HasSuffix(d, []byte("3")) {
		t.Fatalf("get: %v", err)
	}
	for _, bad := range []string{"../audit/2026-11", "2026-13-xx", "", "vault/2026-11", "2026-11-16.enc"} {
		if _, err := s.GetBackup(ctx, bad); !errors.Is(err, ErrBadKey) {
			t.Errorf("key %q must be rejected: %v", bad, err)
		}
	}
	if _, err := s.GetBackup(ctx, "2020-01-01"); !errors.Is(err, ErrNotFound) {
		t.Fatal("missing backup")
	}
}

func TestSchedulerDebounceAndDaily(t *testing.T) {
	s, _, r2 := newSvc(t, true)
	ctx := context.Background()
	_, _ = s.Put(ctx, bundle("A"), "", true)
	sch := NewScheduler(s, slog.New(slog.DiscardHandler))

	t0 := time.Date(2026, 11, 16, 5, 0, 0, 0, time.UTC) // 12:00 WIB (after 02:00, but today's daily already considered below)
	s.now = func() time.Time { return t0 }
	sch.lastDaily = DailyKey(t0) // pretend today's daily already ran
	sch.NotifyWrite(t0)
	sch.Tick(ctx, t0.Add(5*time.Minute))
	if l, _ := r2.List(ctx, "vault/"); len(l) != 0 {
		t.Fatal("must wait for the 10 minute debounce")
	}
	s.now = func() time.Time { return t0.Add(11 * time.Minute) }
	sch.Tick(ctx, t0.Add(11*time.Minute))
	if l, _ := r2.List(ctx, "vault/"); len(l) == 0 {
		t.Fatal("backup due after debounce")
	}
	if !sch.dirtyAt.IsZero() {
		t.Fatal("dirty flag must clear after success")
	}

	// Daily: next day at 02:00 WIB (= 19:00 UTC) with no writes at all.
	nextDay := time.Date(2026, 11, 16, 19, 30, 0, 0, time.UTC)
	s.now = func() time.Time { return nextDay }
	_, _ = s.Put(ctx, bundle("B"), `"1"`, false)
	sch.Tick(ctx, nextDay)
	if _, err := r2.Get(ctx, "vault/2026-11-17.enc"); err != nil {
		t.Fatal("daily backup must run after 02:00 WIB")
	}
	before, _ := r2.List(ctx, "vault/")
	sch.Tick(ctx, nextDay.Add(time.Hour))
	after, _ := r2.List(ctx, "vault/")
	if len(after) != len(before) {
		t.Fatal("only one daily run per day")
	}
}

func TestSchedulerKeepsDirtyOnFailure(t *testing.T) {
	s, _, r2 := newSvc(t, true)
	ctx := context.Background()
	_, _ = s.Put(ctx, bundle("A"), "", true)
	r2.FailPut = true
	sch := NewScheduler(s, slog.New(slog.DiscardHandler))
	t0 := time.Date(2026, 11, 16, 5, 0, 0, 0, time.UTC)
	sch.lastDaily = DailyKey(t0)
	sch.NotifyWrite(t0)
	sch.Tick(ctx, t0.Add(11*time.Minute))
	if sch.dirtyAt.IsZero() {
		t.Fatal("a failed backup must stay pending so the next tick retries")
	}
	r2.FailPut = false
	sch.Tick(ctx, t0.Add(12*time.Minute))
	if !sch.dirtyAt.IsZero() {
		t.Fatal("retry must succeed and clear")
	}
	sch.Run(ctxCancelled()) // returns immediately
}

func ctxCancelled() context.Context {
	c, cancel := context.WithCancel(context.Background())
	cancel()
	return c
}

func TestKeyHelpersUseWIB(t *testing.T) {
	at := time.Date(2026, 12, 31, 18, 0, 0, 0, time.UTC) // 01:00 WIB on Jan 1st
	if DailyKey(at) != "2027-01-01" || MonthlyKey(at) != "2027-01" {
		t.Fatalf("%s %s", DailyKey(at), MonthlyKey(at))
	}
}

func (m *memDrive) ListNamed(context.Context, string) ([]string, error) { return nil, nil }
