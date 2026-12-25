package ghx

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/events"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/ghx/ghfake"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

type note struct {
	mu   sync.Mutex
	list []string
}

func (n *note) Notify(_ context.Context, kind, _, title, body, _ string) {
	n.mu.Lock()
	n.list = append(n.list, kind+"|"+title+"|"+body)
	n.mu.Unlock()
}

func setup(t *testing.T) (*Service, *ghfake.Server, *events.Hub) {
	t.Helper()
	f := ghfake.New()
	t.Cleanup(f.Close)
	st, err := store.Open(context.Background(), t.TempDir()+"/g.db")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	env, _ := crypto.NewEnvelope(make([]byte, 32))
	hub := events.New()
	c := egress.NewPolicy("*").AllowPrivateForTests().Client(5 * time.Second)
	s := New(st.DB, env, c, c, hub, nil)
	s.Base, s.InsecureLogURLs = f.URL, true
	return s, f, hub
}

func TestStepUp(t *testing.T) {
	for _, c := range [][2]string{{"PUT", "/repos/o/r/pulls/3/merge"}, {"POST", "/user/repos"}} {
		if !StepUp(c[0], c[1]) {
			t.Errorf("must require step-up %v", c)
		}
	}
	for _, c := range [][2]string{{"POST", "/repos/o/r/pulls"}, {"PUT", "/user/starred/o/r"}, {"GET", "/user/repos"}, {"PATCH", "/repos/o/r/pulls/3"}} {
		if StepUp(c[0], c[1]) {
			t.Errorf("must not require step-up %v", c)
		}
	}
}

func TestAllowlist(t *testing.T) {
	ok := [][2]string{
		{"GET", "/user"}, {"GET", "/user/repos"}, {"GET", "/repos/alfathandr/site"}, {"GET", "/repos/alfathandr/site/actions/runs"}, {"GET", "/repos/o/r/actions/runs/123/jobs"},
		{"POST", "/repos/o/r/actions/runs/123/rerun-failed-jobs"}, {"POST", "/repos/o/r/actions/workflows/7/dispatches"}, {"POST", "/repos/o/r/actions/workflows/deploy.yml/dispatches"},
		{"GET", "/repos/o/r/actions/jobs/9/logs"}, {"GET", "/repos/o/r/pulls"}, {"GET", "/repos/o/r/releases/latest"}, {"GET", "/repos/o/r/commits/main/check-runs"},
		{"GET", "/user/starred"}, {"GET", "/user/starred/o/r"}, {"PUT", "/user/starred/o/r"}, {"DELETE", "/user/starred/o/r"}, {"POST", "/user/repos"},
		{"GET", "/repos/o/r/branches"}, {"GET", "/repos/o/r/branches/feature/x"}, {"GET", "/repos/o/r/compare/main...feature/x"}, {"GET", "/repos/o/r/readme"},
		{"GET", "/repos/o/r/contents"}, {"GET", "/repos/o/r/contents/src/app/page.tsx"}, {"GET", "/repos/o/r/contents/docs/my file.md"}, {"GET", "/repos/o/r/contents/.env.example"},
		{"GET", "/repos/o/r/git/trees/main"}, {"POST", "/repos/o/r/pulls"}, {"PATCH", "/repos/o/r/pulls/3"}, {"PUT", "/repos/o/r/pulls/3/merge"}, {"GET", "/repos/o/r/pulls/3/files"},
		{"POST", "/repos/o/r/issues/3/comments"},
	}
	for _, c := range ok {
		if !Allowed(c[0], c[1]) {
			t.Errorf("must allow %v", c)
		}
	}
	bad := [][2]string{
		{"DELETE", "/repos/o/r"}, {"PATCH", "/repos/o/r"}, {"POST", "/repos/o/r/git/refs"}, {"PUT", "/repos/o/r/contents/x"}, {"GET", "/repos/o/r/contents/.env"}, {"GET", "/repos/o/r/contents/app/.env.production"}, {"GET", "/repos/o/r/contents/deploy/key.pem"}, {"GET", "/repos/o/r/contents/a/../b"}, {"GET", "/repos/o/r/contents/id_rsa"},
		{"GET", "/repos/o/r/actions/secrets"}, {"POST", "/repos/o/r/hooks"}, {"GET", "/user/keys"}, {"DELETE", "/repos/o/r/actions/runs/1"}, {"GET", "/repos/o/r/actions/runs/../../secrets"},
		{"GET", "/orgs/o/members"}, {"POST", "/repos/o/r/pulls/1/merge"}, {"GET", "/repos/o/r/issues"}, {"DELETE", "/repos/o/r/pulls/1"}, {"PUT", "/repos/o/r/pulls"}, {"DELETE", "/user/repos"}, {"DELETE", "/repos/o/r/branches/main"},
	}
	for _, c := range bad {
		if Allowed(c[0], c[1]) {
			t.Errorf("must refuse %v", c)
		}
	}
}

func TestTokensSealedProxyAndLogs(t *testing.T) {
	s, f, _ := setup(t)
	ctx := context.Background()
	if _, err := s.Add(ctx, "Personal", "github_pat_wrong_0123456789abcdef"); !errors.Is(err, ErrBadToken) {
		t.Fatalf("bad token: %v", err)
	}
	tk, err := s.Add(ctx, "Personal", ghfake.Token)
	if err != nil || tk.Login != "alfathandr" {
		t.Fatalf("add: %v %+v", err, tk)
	}
	var raw []byte
	_ = s.DB.QueryRow(`SELECT enc_token FROM gh_tokens`).Scan(&raw)
	if strings.Contains(string(raw), ghfake.Token) {
		t.Fatal("token must be sealed")
	}
	code, b, _, err := s.Proxy(ctx, tk.ID, "GET", "/user/repos", "", nil, "")
	if err != nil || code != 200 || !strings.Contains(string(b), "alfathandr/site") {
		t.Fatalf("repos: %v %d", err, code)
	}
	if _, _, _, err := s.Proxy(ctx, tk.ID, "DELETE", "/repos/alfathandr/site", "", nil, ""); !errors.Is(err, ErrNotAllowed) {
		t.Fatalf("delete refused: %v", err)
	}
	// Logs: the redirect is followed without the token and returned as text.
	code, b, ct, err := s.Proxy(ctx, tk.ID, "GET", "/repos/alfathandr/site/actions/jobs/1011/logs", "", nil, "")
	if err != nil || code != 200 || !strings.HasPrefix(ct, "text/plain") || !strings.Contains(string(b), "exit code 1") {
		t.Fatalf("logs: %v %d %q %s", err, code, ct, b)
	}
	if err := s.Delete(ctx, tk.ID); err != nil {
		t.Fatal(err)
	}
	if _, _, _, err := s.Proxy(ctx, tk.ID, "GET", "/user", "", nil, ""); !errors.Is(err, ErrNotFound) {
		t.Fatalf("after delete: %v", err)
	}
	_ = f
}

func TestWebhookVerifyAlertOnMainFailureAndPolling(t *testing.T) {
	s, f, hub := setup(t)
	ctx := context.Background()
	tk, _ := s.Add(ctx, "P", ghfake.Token)
	sec, err := s.Secret(ctx)
	if err != nil || len(sec) != 64 {
		t.Fatalf("secret: %v", err)
	}
	if again, _ := s.Secret(ctx); again != sec {
		t.Fatal("secret must be stable")
	}
	body := []byte(`{"action":"completed","workflow_run":{"id":555,"name":"Deploy","conclusion":"failure","head_branch":"main"},"repository":{"full_name":"alfathandr/site","default_branch":"main"}}`)
	m := hmac.New(sha256.New, []byte(sec))
	m.Write(body)
	if err := s.Verify(ctx, body, "sha256="+hex.EncodeToString(m.Sum(nil))); err != nil {
		t.Fatalf("valid signature: %v", err)
	}
	if err := s.Verify(ctx, body, "sha256=00"); !errors.Is(err, ErrSignature) {
		t.Fatalf("forged: %v", err)
	}
	ch, cancel := hub.Subscribe()
	defer cancel()
	n := &note{}
	s.Ingest(ctx, "workflow_run", body, n)
	s.Ingest(ctx, "workflow_run", body, n) // delivered twice by GitHub: one alert
	if len(n.list) != 1 || !strings.Contains(n.list[0], "alfathandr/site: Deploy failed on main") {
		t.Fatalf("alerts: %v", n.list)
	}
	select {
	case e := <-ch:
		if e.Type != "gh" {
			t.Fatalf("event %v", e.Type)
		}
	case <-time.After(time.Second):
		t.Fatal("no realtime event")
	}
	// A failure on a feature branch is not an alert; the polling backup finds a failed run on main.
	s.Ingest(ctx, "workflow_run", []byte(`{"action":"completed","workflow_run":{"id":556,"name":"CI","conclusion":"failure","head_branch":"feature/x"},"repository":{"full_name":"alfathandr/site","default_branch":"main"}}`), n)
	if len(n.list) != 1 {
		t.Fatalf("feature branch must not alert: %v", n.list)
	}
	if err := s.SetWatch(ctx, tk.ID, []string{"alfathandr/site", "../etc/passwd", "alfathandr/api"}); err != nil {
		t.Fatal(err)
	}
	var cnt int
	_ = s.DB.QueryRow(`SELECT COUNT(*) FROM gh_watch`).Scan(&cnt)
	if cnt != 2 {
		t.Fatalf("invalid repo names must be dropped: %d", cnt)
	}
	run := f.FailMain("alfathandr/api")
	s.Poll(ctx, n)
	s.Poll(ctx, n) // dedupe
	found := 0
	for _, x := range n.list {
		if strings.Contains(x, "alfathandr/api: Deploy failed") {
			found++
		}
	}
	if found != 1 {
		t.Fatalf("polling alert: %v (run %v)", n.list, run["id"])
	}
}
