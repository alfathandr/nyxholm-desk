package audit

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/drive"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/objstore"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

type memNamed struct {
	files map[string][]byte
	ids   map[string]string
	fail  error
}

func newMemNamed() *memNamed { return &memNamed{files: map[string][]byte{}, ids: map[string]string{}} }

func (m *memNamed) Find(context.Context) (*drive.File, error) { return nil, drive.ErrNotFound }
func (m *memNamed) Download(_ context.Context, id string) ([]byte, error) {
	for n, i := range m.ids {
		if i == id {
			return bytes.Clone(m.files[n]), nil
		}
	}
	return nil, errors.New("missing")
}
func (m *memNamed) Create(context.Context, []byte) (*drive.File, error) { return nil, errors.New("x") }
func (m *memNamed) Update(_ context.Context, id string, d []byte) (*drive.File, error) {
	if m.fail != nil {
		return nil, m.fail
	}
	for n, i := range m.ids {
		if i == id {
			m.files[n] = bytes.Clone(d)
		}
	}
	return &drive.File{ID: id}, nil
}
func (m *memNamed) FindNamed(_ context.Context, name string) (*drive.File, error) {
	if m.fail != nil {
		return nil, m.fail
	}
	if id, ok := m.ids[name]; ok {
		return &drive.File{ID: id}, nil
	}
	return nil, drive.ErrNotFound
}
func (m *memNamed) CreateNamed(_ context.Context, name string, d []byte) (*drive.File, error) {
	m.files[name], m.ids[name] = bytes.Clone(d), "id-"+name
	return &drive.File{ID: m.ids[name]}, nil
}

func (m *memNamed) Delete(_ context.Context, id string) error {
	for n, i := range m.ids {
		if i == id {
			delete(m.files, n)
			delete(m.ids, n)
		}
	}
	return nil
}

func setup(t *testing.T) (*store.Store, *Recorder) {
	t.Helper()
	st, err := store.Open(context.Background(), t.TempDir()+"/a.db")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	return st, New(st, slog.New(slog.DiscardHandler))
}

func add(t *testing.T, st *store.Store, id string, at time.Time, action string) {
	t.Helper()
	if err := st.InsertAudit(context.Background(), db.InsertAuditParams{ID: id, At: at.Unix(), Action: action, Outcome: Success, Actor: "alfathandr@gmail.com", Ip: "203.0.113.1", Detail: `{"k":"v"}`}); err != nil {
		t.Fatal(err)
	}
}

func TestFlushWritesMonthlyJSONLToBothSinksAndMarksFlushed(t *testing.T) {
	ctx := context.Background()
	st, _ := setup(t)
	d, r2 := newMemNamed(), objstore.NewMemory()
	f := NewFlusher(st, slog.New(slog.DiscardHandler), DriveSink{Client: func(context.Context) (drive.Client, error) { return d, nil }}, R2Sink{Store: r2})

	add(t, st, "a1", time.Date(2026, 11, 16, 10, 0, 0, 0, time.UTC), ActionLogin)
	add(t, st, "a2", time.Date(2026, 11, 20, 10, 0, 0, 0, time.UTC), ActionVaultWrite)
	add(t, st, "b1", time.Date(2026, 12, 1, 10, 0, 0, 0, time.UTC), ActionLogin) // different month
	n, err := f.Flush(ctx)
	if err != nil || n != 3 {
		t.Fatalf("flush: n=%d err=%v", n, err)
	}
	nov := string(d.files["audit/2026-11.jsonl"])
	if strings.Count(nov, "\n") != 2 || !strings.Contains(nov, `"id":"a1"`) || !strings.Contains(nov, `"detail":{"k":"v"}`) || strings.Contains(nov, "b1") {
		t.Fatalf("november file: %q", nov)
	}
	if got, _ := r2.Get(ctx, "audit/2026-12.jsonl"); !strings.Contains(string(got), `"id":"b1"`) {
		t.Fatal("december file in R2")
	}
	if rows, _ := st.ListUnflushedAudit(ctx, 10); len(rows) != 0 {
		t.Fatal("rows must be marked flushed")
	}
	// Appending later keeps earlier lines and adds only the new one.
	add(t, st, "a3", time.Date(2026, 11, 25, 10, 0, 0, 0, time.UTC), ActionLogout)
	if _, err := f.Flush(ctx); err != nil {
		t.Fatal(err)
	}
	if nov := string(d.files["audit/2026-11.jsonl"]); strings.Count(nov, "\n") != 3 {
		t.Fatalf("append: %q", nov)
	}
}

func TestFlushUsesWIBMonthBoundary(t *testing.T) {
	ctx := context.Background()
	st, _ := setup(t)
	r2 := objstore.NewMemory()
	f := NewFlusher(st, slog.New(slog.DiscardHandler), R2Sink{Store: r2})
	add(t, st, "x", time.Date(2026, 11, 30, 18, 30, 0, 0, time.UTC), ActionLogin) // 01:30 WIB on 1 Dec
	_, _ = f.Flush(ctx)
	if _, err := r2.Get(ctx, "audit/2026-12.jsonl"); err != nil {
		t.Fatal("entries are filed by WIB month")
	}
}

func TestFlushIsIdempotentAndRetriesFailedSinksWithoutDuplicates(t *testing.T) {
	ctx := context.Background()
	st, _ := setup(t)
	d, r2 := newMemNamed(), objstore.NewMemory()
	f := NewFlusher(st, slog.New(slog.DiscardHandler), DriveSink{Client: func(context.Context) (drive.Client, error) { return d, nil }}, R2Sink{Store: r2})
	add(t, st, "a1", time.Date(2026, 11, 16, 10, 0, 0, 0, time.UTC), ActionLogin)

	r2.FailPut = true // R2 down, Drive fine
	n, err := f.Flush(ctx)
	if err == nil || n != 0 {
		t.Fatalf("a failing sink must keep the rows queued: n=%d err=%v", n, err)
	}
	if rows, _ := st.ListUnflushedAudit(ctx, 10); len(rows) != 1 {
		t.Fatal("row must remain unflushed")
	}
	r2.FailPut = false
	if n, err := f.Flush(ctx); err != nil || n != 1 {
		t.Fatalf("retry: %d %v", n, err)
	}
	if got := string(d.files["audit/2026-11.jsonl"]); strings.Count(got, `"id":"a1"`) != 1 {
		t.Fatalf("Drive must not get a duplicate line after the retry: %q", got)
	}
}

func TestPendingAndNoSinks(t *testing.T) {
	ctx := context.Background()
	st, _ := setup(t)
	f := NewFlusher(st, slog.New(slog.DiscardHandler))
	add(t, st, "a", time.Now().Add(-20*time.Minute), ActionLogin)
	if n, err := f.Flush(ctx); err != nil || n != 0 {
		t.Fatal("no sinks: rows stay queued")
	}
	n, age, err := f.Pending(ctx)
	if err != nil || n != 1 || age < 19*time.Minute {
		t.Fatalf("pending: %d %v %v", n, age, err)
	}
	st2, _ := setup(t)
	if n, age, _ := NewFlusher(st2, slog.New(slog.DiscardHandler)).Pending(ctx); n != 0 || age != 0 {
		t.Fatal("empty queue")
	}
}

func TestDriveSinkErrorsAndEncodeNew(t *testing.T) {
	d := newMemNamed()
	d.fail = errors.New("drive down")
	s := DriveSink{Client: func(context.Context) (drive.Client, error) { return d, nil }}
	if err := s.Append(context.Background(), "2026-11", []Line{{ID: "x"}}); err == nil {
		t.Fatal("drive errors must surface")
	}
	notLinked := DriveSink{Client: func(context.Context) (drive.Client, error) { return nil, errors.New("not linked") }}
	if err := notLinked.Append(context.Background(), "2026-11", []Line{{ID: "x"}}); err == nil {
		t.Fatal("client errors must surface")
	}
	out, added, _ := encodeNew([]byte(`{"id":"a"}`), []Line{{ID: "a"}, {ID: "b"}})
	if added != 1 || strings.Count(string(out), "\n") != 2 {
		t.Fatalf("dedupe + newline repair: %d %q", added, out)
	}
	if DriveSink.Name(DriveSink{}) != "drive" || R2Sink.Name(R2Sink{}) != "r2" {
		t.Fatal("names")
	}
}

func (m *memNamed) ListNamed(context.Context, string) ([]string, error) { return nil, nil }
