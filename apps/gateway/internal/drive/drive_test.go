package drive

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"
)

// fakeDrive implements just enough of Drive v3 (appDataFolder list/get/create/update) to verify
// that we send the right requests and parse the right responses.
type fakeDrive struct {
	mu       sync.Mutex
	files    map[string]*stored
	requests []string
	queries  []string
	status   int // when non-zero, every call fails with it
}

type stored struct {
	name    string
	parents []string
	data    []byte
	version int64
}

func newFake(t *testing.T) (*fakeDrive, *API) {
	t.Helper()
	f := &fakeDrive{files: map[string]*stored{}}
	srv := httptest.NewServer(http.HandlerFunc(f.serve))
	t.Cleanup(srv.Close)
	a, err := New(context.Background(), srv.Client(), srv.URL)
	if err != nil {
		t.Fatal(err)
	}
	return f, a
}

func (f *fakeDrive) serve(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.requests = append(f.requests, r.Method+" "+r.URL.Path)
	if f.status != 0 {
		w.WriteHeader(f.status)
		_, _ = w.Write([]byte(`{"error":{"code":` + http.StatusText(f.status) + `}}`))
		return
	}
	w.Header().Set("Content-Type", "application/json")
	path := r.URL.Path
	switch {
	case r.Method == http.MethodGet && strings.HasSuffix(path, "/files"):
		q := r.URL.Query().Get("q")
		f.queries = append(f.queries, r.URL.Query().Get("spaces")+"|"+q)
		var items []map[string]any
		for id, s := range f.files {
			if strings.Contains(q, "name = '"+s.name+"'") {
				items = append(items, map[string]any{"id": id, "version": itoa(s.version), "size": itoa(int64(len(s.data)))})
			}
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"files": items})
	case r.Method == http.MethodGet && r.URL.Query().Get("alt") == "media":
		id := path[strings.LastIndex(path, "/")+1:]
		s, ok := f.files[id]
		if !ok {
			w.WriteHeader(404)
			return
		}
		_, _ = w.Write(s.data)
	case r.Method == http.MethodPost && strings.Contains(path, "/upload/") && strings.HasSuffix(path, "/files"):
		meta, data := parseMultipart(f, r)
		id := "file-" + strconv.Itoa(len(f.files)+1)
		f.files[id] = &stored{name: meta["name"].(string), parents: toStrings(meta["parents"]), data: data, version: 1}
		_ = json.NewEncoder(w).Encode(map[string]any{"id": id, "version": "1", "size": itoa(int64(len(data)))})
	case r.Method == http.MethodPatch && strings.Contains(path, "/upload/"):
		id := path[strings.LastIndex(path, "/")+1:]
		s, ok := f.files[id]
		if !ok {
			w.WriteHeader(404)
			return
		}
		_, data := parseMultipart(f, r)
		s.data = data
		s.version++
		_ = json.NewEncoder(w).Encode(map[string]any{"id": id, "version": itoa(s.version), "size": itoa(int64(len(data)))})
	default:
		w.WriteHeader(400)
	}
}

func itoa(n int64) string { return strconv.FormatInt(n, 10) } // Drive encodes int64 fields as JSON strings

func toStrings(v any) []string {
	var out []string
	if a, ok := v.([]any); ok {
		for _, x := range a {
			out = append(out, x.(string))
		}
	}
	return out
}

func parseMultipart(f *fakeDrive, r *http.Request) (map[string]any, []byte) {
	_, params, _ := mime.ParseMediaType(r.Header.Get("Content-Type"))
	mr := multipart.NewReader(r.Body, params["boundary"])
	var meta map[string]any
	var data []byte
	i := 0
	for {
		p, err := mr.NextPart()
		if err != nil {
			break
		}
		b, _ := io.ReadAll(p)
		if i == 0 {
			_ = json.Unmarshal(b, &meta)
		} else {
			data = b
		}
		i++
	}
	return meta, data
}

func TestCreateFindDownloadUpdateRoundTrip(t *testing.T) {
	f, a := newFake(t)
	ctx := context.Background()
	if _, err := a.Find(ctx); !errors.Is(err, ErrNotFound) {
		t.Fatalf("empty appData must be ErrNotFound, got %v", err)
	}
	created, err := a.Create(ctx, []byte("NYXV-bundle-1"))
	if err != nil || created.ID == "" || created.Version != 1 {
		t.Fatalf("create: %+v %v", created, err)
	}
	if s := f.files[created.ID]; s.name != VaultFileName || len(s.parents) != 1 || s.parents[0] != "appDataFolder" {
		t.Fatalf("file must be created in appDataFolder with the fixed name: %+v", s)
	}
	found, err := a.Find(ctx)
	if err != nil || found.ID != created.ID {
		t.Fatalf("find: %+v %v", found, err)
	}
	if q := f.queries[len(f.queries)-1]; !strings.HasPrefix(q, "appDataFolder|") || !strings.Contains(q, "vault.v1.enc") || !strings.Contains(q, "trashed = false") {
		t.Fatalf("query must target appDataFolder and the fixed name: %q", q)
	}
	data, err := a.Download(ctx, found.ID)
	if err != nil || string(data) != "NYXV-bundle-1" {
		t.Fatalf("download: %q %v", data, err)
	}
	up, err := a.Update(ctx, found.ID, []byte("NYXV-bundle-2"))
	if err != nil || up.Version != 2 || up.ETag() != `"2"` {
		t.Fatalf("update: %+v %v", up, err)
	}
	if d, _ := a.Download(ctx, found.ID); string(d) != "NYXV-bundle-2" {
		t.Fatal("update must replace content")
	}
}

func TestFindRefusesAmbiguousAppData(t *testing.T) {
	f, a := newFake(t)
	f.files["a"] = &stored{name: VaultFileName, data: []byte("1"), version: 1}
	f.files["b"] = &stored{name: VaultFileName, data: []byte("2"), version: 1}
	if _, err := a.Find(context.Background()); err == nil || errors.Is(err, ErrNotFound) {
		t.Fatalf("two vault files must be an error, got %v", err)
	}
}

func TestAuthFailureMapsToErrUnauthorized(t *testing.T) {
	f, a := newFake(t)
	f.status = http.StatusUnauthorized
	if _, err := a.Find(context.Background()); !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("401 must be ErrUnauthorized, got %v", err)
	}
	f.status = http.StatusInternalServerError
	if _, err := a.Find(context.Background()); err == nil || errors.Is(err, ErrUnauthorized) {
		t.Fatalf("500 is a plain error, got %v", err)
	}
}

func TestNotFoundDownload(t *testing.T) {
	_, a := newFake(t)
	if _, err := a.Download(context.Background(), "nope"); err == nil {
		t.Fatal("missing file must error")
	}
}

func TestETag(t *testing.T) {
	if (File{Version: 17}).ETag() != `"17"` {
		t.Fatal("etag")
	}
}

func TestNamedFilesAndNameValidation(t *testing.T) {
	f, a := newFake(t)
	ctx := context.Background()
	if _, err := a.FindNamed(ctx, "audit/2026-11.jsonl"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("absent: %v", err)
	}
	created, err := a.CreateNamed(ctx, "audit/2026-11.jsonl", []byte("{}\n"))
	if err != nil {
		t.Fatal(err)
	}
	if s := f.files[created.ID]; s.name != "audit/2026-11.jsonl" || s.parents[0] != "appDataFolder" {
		t.Fatalf("created: %+v", s)
	}
	if got, err := a.FindNamed(ctx, "audit/2026-11.jsonl"); err != nil || got.ID != created.ID {
		t.Fatalf("find: %v", err)
	}
	// The vault file and the audit file are independent.
	if _, err := a.Find(ctx); !errors.Is(err, ErrNotFound) {
		t.Fatal("vault file must not be confused with other app files")
	}
	for _, bad := range []string{"", "a' or name contains '", "../x", "a b", "x\n"} {
		if _, err := a.FindNamed(ctx, bad); err == nil || errors.Is(err, ErrNotFound) {
			t.Errorf("name %q must be rejected before reaching the Drive query: %v", bad, err)
		}
		if _, err := a.CreateNamed(ctx, bad, nil); err == nil {
			t.Errorf("create %q must be rejected", bad)
		}
	}
}
