package objstore

import (
	"context"
	"encoding/xml"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
)

// fakeS3 implements the three S3 calls we use (path style) and records auth headers.
type fakeS3 struct {
	mu      sync.Mutex
	objects map[string][]byte
	seenKey string
	srv     *httptest.Server
}

func newFakeS3(t *testing.T) *fakeS3 {
	f := &fakeS3{objects: map[string][]byte{}}
	f.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		f.seenKey = r.Header.Get("Authorization")
		path := strings.TrimPrefix(r.URL.Path, "/")
		bucket, key, _ := strings.Cut(path, "/")
		if bucket != "nyxholm-dev-backup" {
			http.Error(w, "bad bucket", 404)
			return
		}
		switch {
		case r.Method == http.MethodPut && key != "":
			b, _ := io.ReadAll(r.Body)
			f.objects[key] = b
			w.WriteHeader(200)
		case r.Method == http.MethodGet && key != "":
			b, ok := f.objects[key]
			if !ok {
				w.WriteHeader(404)
				_, _ = w.Write([]byte(`<?xml version="1.0"?><Error><Code>NoSuchKey</Code><Message>nope</Message></Error>`))
				return
			}
			_, _ = w.Write(b)
		case r.Method == http.MethodGet && r.URL.Query().Get("list-type") == "2":
			type content struct {
				Key          string
				Size         int
				LastModified string
			}
			var res struct {
				XMLName     xml.Name `xml:"ListBucketResult"`
				IsTruncated bool
				Contents    []content
			}
			for k, v := range f.objects {
				if strings.HasPrefix(k, r.URL.Query().Get("prefix")) {
					res.Contents = append(res.Contents, content{Key: k, Size: len(v), LastModified: time.Now().UTC().Format(time.RFC3339)})
				}
			}
			_ = xml.NewEncoder(w).Encode(res)
		default:
			http.Error(w, "unsupported", 400)
		}
	}))
	t.Cleanup(f.srv.Close)
	return f
}

func newS3(t *testing.T, f *fakeS3) *S3 {
	return NewS3(Config{Endpoint: f.srv.URL, Bucket: "nyxholm-dev-backup", AccessKeyID: "AKID", SecretAccessKey: "SECRET"},
		egress.NewPolicy().AllowPrivateForTests().Client(5*time.Second))
}

func TestS3PutGetListAgainstFake(t *testing.T) {
	f := newFakeS3(t)
	s := newS3(t, f)
	ctx := context.Background()

	if err := s.Put(ctx, "vault/2026-11-16.enc", []byte("ciphertext-1")); err != nil {
		t.Fatal(err)
	}
	if err := s.Put(ctx, "vault/2026-11.enc", []byte("ciphertext-2")); err != nil {
		t.Fatal(err)
	}
	if err := s.Put(ctx, "audit/2026-11.jsonl", []byte("x")); err != nil {
		t.Fatal(err)
	}
	got, err := s.Get(ctx, "vault/2026-11-16.enc")
	if err != nil || string(got) != "ciphertext-1" {
		t.Fatalf("get: %q %v", got, err)
	}
	if _, err := s.Get(ctx, "vault/missing.enc"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("missing key must be ErrNotFound, got %v", err)
	}
	list, err := s.List(ctx, "vault/")
	if err != nil || len(list) != 2 || list[0].Key != "vault/2026-11-16.enc" || list[0].Size != 12 {
		t.Fatalf("list: %+v %v", list, err)
	}
	if !strings.HasPrefix(f.seenKey, "AWS4-HMAC-SHA256") {
		t.Fatalf("requests must be SigV4 signed, got %q", f.seenKey)
	}
	if strings.Contains(f.seenKey, "SECRET") {
		t.Fatal("the secret key must never be sent")
	}
}

func TestMemoryStoreContract(t *testing.T) {
	m := NewMemory()
	ctx := context.Background()
	_ = m.Put(ctx, "b", []byte("2"))
	_ = m.Put(ctx, "a/1", []byte("1"))
	_ = m.Put(ctx, "a/2", []byte("22"))
	if d, err := m.Get(ctx, "a/2"); err != nil || string(d) != "22" {
		t.Fatal("get")
	}
	if _, err := m.Get(ctx, "zz"); !errors.Is(err, ErrNotFound) {
		t.Fatal("not found")
	}
	if l, _ := m.List(ctx, "a/"); len(l) != 2 || l[0].Key != "a/1" {
		t.Fatalf("list %+v", l)
	}
	d, _ := m.Get(ctx, "b")
	d[0] = 'X'
	if again, _ := m.Get(ctx, "b"); string(again) != "2" {
		t.Fatal("Get must return a copy")
	}
	m.FailPut = true
	if err := m.Put(ctx, "c", nil); err == nil {
		t.Fatal("FailPut")
	}
}
