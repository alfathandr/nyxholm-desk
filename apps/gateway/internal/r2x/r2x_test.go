package r2x

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/r2x/r2fake"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

const (
	acct = "0123456789abcdef0123456789abcdef"
	cfID = "cf-1"
)

func setup(t *testing.T) (*Service, *r2fake.Server) {
	t.Helper()
	f := r2fake.New()
	t.Cleanup(f.Close)
	st, err := store.Open(context.Background(), t.TempDir()+"/r.db")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	if _, err := st.DB.Exec(`INSERT INTO cf_accounts(id,label,enc_token,accounts,created_at) VALUES(?,?,?,?,?)`, cfID, "x", []byte("x"), "[]", 1); err != nil {
		t.Fatal(err)
	}
	env, _ := crypto.NewEnvelope(make([]byte, 32))
	s := New(st.DB, env, egress.NewPolicy("*").AllowPrivateForTests().Client(5*time.Second))
	s.EndpointOverride = f.URL
	return s, f
}

func TestKeysSealedAndRequired(t *testing.T) {
	s, f := setup(t)
	ctx := context.Background()
	if _, err := s.List(ctx, cfID, acct, "assets", "", ""); !errors.Is(err, ErrNoKeys) {
		t.Fatalf("without keys: %v", err)
	}
	if err := s.SetKeys(ctx, cfID, "short", "x"); !errors.Is(err, ErrInvalid) {
		t.Fatalf("short keys: %v", err)
	}
	if err := s.SetKeys(ctx, "unknown", "AKIAEXAMPLEEXAMPLE0", strings.Repeat("s", 40)); !errors.Is(err, ErrInvalid) {
		t.Fatalf("unknown account: %v", err)
	}
	secret := strings.Repeat("s", 40)
	if err := s.SetKeys(ctx, cfID, "AKIAEXAMPLEEXAMPLE0", secret); err != nil {
		t.Fatal(err)
	}
	var raw []byte
	_ = s.DB.QueryRow(`SELECT enc_secret FROM cf_r2_keys`).Scan(&raw)
	if strings.Contains(string(raw), secret) {
		t.Fatal("secret must be sealed")
	}
	if id, ok := s.Keys(ctx, cfID); !ok || id != "AKIAEXAMPLEEXAMPLE0" {
		t.Fatal("keys not reported")
	}
	if _, err := s.List(ctx, cfID, acct, "assets", "", ""); err != nil {
		t.Fatal(err)
	}
	if len(f.Seen) == 0 || f.Seen[0] != "AKIAEXAMPLEEXAMPLE0" {
		t.Fatalf("requests must be signed with the saved key: %v", f.Seen)
	}
	if _, err := s.List(ctx, cfID, "../x", "assets", "", ""); !errors.Is(err, ErrInvalid) {
		t.Fatalf("bad account: %v", err)
	}
	if _, err := s.List(ctx, cfID, acct, "Bad_Bucket", "", ""); !errors.Is(err, ErrInvalid) {
		t.Fatalf("bad bucket: %v", err)
	}
	_ = s.DeleteKeys(ctx, cfID)
	if _, ok := s.Keys(ctx, cfID); ok {
		t.Fatal("keys not removed")
	}
}

func TestBrowseCopyMoveDeletePresignAndGet(t *testing.T) {
	s, f := setup(t)
	ctx := context.Background()
	_ = s.SetKeys(ctx, cfID, "AKIAEXAMPLEEXAMPLE0", strings.Repeat("s", 40))
	root, err := s.List(ctx, cfID, acct, "assets", "", "")
	if err != nil || len(root.Folders) != 2 || root.Folders[0] != "docs/" || len(root.Objects) != 2 {
		t.Fatalf("root listing: %v %+v", err, root)
	}
	docs, _ := s.List(ctx, cfID, acct, "assets", "docs/", "")
	if len(docs.Objects) != 2 || docs.Objects[0].Key != "docs/a.md" {
		t.Fatalf("docs listing: %+v", docs)
	}
	m, err := s.Head(ctx, cfID, acct, "assets", "logo.png")
	if err != nil || m.Size != 7 || m.ContentType != "image/png" {
		t.Fatalf("head: %v %+v", err, m)
	}
	o, err := s.Get(ctx, cfID, acct, "assets", "readme.txt", 6)
	if err != nil {
		t.Fatal(err)
	}
	b, _ := io.ReadAll(o.Body)
	_ = o.Body.Close()
	if string(b) != "r2" {
		t.Fatalf("range read: %q", b)
	}
	if err := s.Copy(ctx, cfID, acct, "assets", "docs/a.md", "docs/renamed.md", true); err != nil {
		t.Fatal(err)
	}
	if k := f.Keys("assets"); !contains(k, "docs/renamed.md") || contains(k, "docs/a.md") {
		t.Fatalf("move: %v", k)
	}
	if err := s.Copy(ctx, cfID, acct, "assets", "x", "x", false); !errors.Is(err, ErrInvalid) {
		t.Fatalf("same key: %v", err)
	}
	n, err := s.Delete(ctx, cfID, acct, "assets", []string{"docs/b.md", "docs/renamed.md"})
	if err != nil || n != 2 || contains(f.Keys("assets"), "docs/b.md") {
		t.Fatalf("delete: %v %d", err, n)
	}
	u, err := s.Presign(ctx, cfID, acct, "assets", "logo.png", "GET", time.Hour)
	if err != nil || !strings.Contains(u, "X-Amz-Signature") || !strings.Contains(u, "X-Amz-Expires=3600") {
		t.Fatalf("presign: %v %s", err, u)
	}
	resp, err := http.Get(u)
	if err != nil {
		t.Fatal(err)
	}
	pb, _ := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if string(pb) != "PNGDATA" {
		t.Fatalf("presigned download: %q", pb)
	}
	for _, d := range []time.Duration{time.Second, 8 * 24 * time.Hour} {
		if _, err := s.Presign(ctx, cfID, acct, "assets", "logo.png", "GET", d); !errors.Is(err, ErrInvalid) {
			t.Fatalf("expiry %v must be refused", d)
		}
	}
	if _, err := s.Presign(ctx, cfID, acct, "assets", "k", "DELETE", time.Hour); !errors.Is(err, ErrInvalid) {
		t.Fatal("only GET and PUT are presigned")
	}
}

func TestMultipartResume(t *testing.T) {
	s, f := setup(t)
	ctx := context.Background()
	_ = s.SetKeys(ctx, cfID, "AKIAEXAMPLEEXAMPLE0", strings.Repeat("s", 40))
	id, err := s.MPUStart(ctx, cfID, acct, "assets", "big/video.bin", "application/octet-stream")
	if err != nil {
		t.Fatal(err)
	}
	p1 := bytes.Repeat([]byte("a"), 100)
	e1, err := s.MPUPart(ctx, cfID, acct, "assets", "big/video.bin", id, 1, p1)
	if err != nil {
		t.Fatal(err)
	}
	// "Connection lost": a fresh client asks which parts exist and sends only the rest.
	parts, err := s.MPUParts(ctx, cfID, acct, "assets", "big/video.bin", id)
	if err != nil || len(parts) != 1 || parts[0].N != 1 || parts[0].ETag != e1 {
		t.Fatalf("resume state: %v %+v", err, parts)
	}
	p2 := bytes.Repeat([]byte("b"), 50)
	e2, _ := s.MPUPart(ctx, cfID, acct, "assets", "big/video.bin", id, 2, p2)
	if err := s.MPUComplete(ctx, cfID, acct, "assets", "big/video.bin", id, []Part{{N: 2, ETag: e2}, {N: 1, ETag: e1}}); err != nil {
		t.Fatal(err)
	}
	if got := f.Data("assets", "big/video.bin"); !bytes.Equal(got, append(p1, p2...)) {
		t.Fatalf("assembled object: %d bytes", len(got))
	}
	if _, err := s.MPUPart(ctx, cfID, acct, "assets", "k", id, 0, p1); !errors.Is(err, ErrInvalid) {
		t.Fatal("part 0 refused")
	}
	if _, err := s.MPUPart(ctx, cfID, acct, "assets", "k", id, 1, make([]byte, MaxPart+1)); !errors.Is(err, ErrInvalid) {
		t.Fatal("oversized part refused")
	}
	id2, _ := s.MPUStart(ctx, cfID, acct, "assets", "tmp", "")
	if err := s.MPUAbort(ctx, cfID, acct, "assets", "tmp", id2); err != nil {
		t.Fatal(err)
	}
}

func contains(l []string, s string) bool {
	for _, x := range l {
		if x == s {
			return true
		}
	}
	return false
}
