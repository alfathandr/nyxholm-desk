package cfx

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/cfx/cffake"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

const tok = "cf-test-token-0123456789abcdef"

func setup(t *testing.T) (*Service, *cffake.Server) {
	t.Helper()
	f := cffake.New(tok)
	t.Cleanup(f.Close)
	st, err := store.Open(context.Background(), t.TempDir()+"/c.db")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	env, _ := crypto.NewEnvelope(make([]byte, 32))
	s := New(st.DB, env, egress.NewPolicy("*").AllowPrivateForTests().Client(5*time.Second), nil)
	s.Base = f.URL
	return s, f
}

func TestAllowlistRefusesEverythingDangerous(t *testing.T) {
	z := strings.Repeat("a", 32)
	a := strings.Repeat("b", 32)
	ok := [][2]string{
		{"GET", "/zones"}, {"GET", "/zones/" + z}, {"PATCH", "/zones/" + z + "/settings/ssl"}, {"POST", "/zones/" + z + "/purge_cache"},
		{"POST", "/zones/" + z + "/dns_records"}, {"DELETE", "/zones/" + z + "/dns_records/" + z}, {"GET", "/zones/" + z + "/dns_records/export"},
		{"POST", "/zones/" + z + "/dns_records/import"}, {"GET", "/accounts/" + a + "/cfd_tunnel"}, {"POST", "/accounts/" + a + "/r2/buckets"},
		{"DELETE", "/accounts/" + a + "/r2/buckets/assets"}, {"PUT", "/accounts/" + a + "/r2/buckets/assets/cors"}, {"POST", "/graphql"},
		{"POST", "/zones/" + z + "/email/routing/rules"}, {"GET", "/accounts/" + a + "/pages/projects"},
	}
	for _, c := range ok {
		if !Allowed(c[0], c[1]) {
			t.Errorf("must allow %v", c)
		}
	}
	bad := [][2]string{
		{"DELETE", "/zones/" + z}, {"POST", "/zones"}, {"PATCH", "/zones/" + z}, {"PATCH", "/zones/" + z + "/settings/ssl_recommender"},
		{"GET", "/accounts/" + a + "/cfd_tunnel/abc/token"}, {"GET", "/accounts/" + a + "/members"}, {"GET", "/user"}, {"GET", "/user/billing/profile"},
		{"POST", "/accounts/" + a + "/cfd_tunnel"}, {"DELETE", "/accounts/" + a + "/cfd_tunnel/abc"}, {"PUT", "/accounts/" + a + "/workers/scripts/x"},
		{"GET", "/zones/" + z + "/../../user"}, {"GET", "/zones/nothex/dns_records"}, {"POST", "/zones/" + z + "/dns_records/" + z}, {"DELETE", "/zones"},
		{"GET", "/zones/" + z + "/settings/../x"}, {"GET", "/client/v4/zones"}, {"GET", "//zones"},
	}
	for _, c := range bad {
		if Allowed(c[0], c[1]) {
			t.Errorf("must refuse %v", c)
		}
	}
	if !Destructive("DELETE", "/x") || Destructive("POST", "/x") {
		t.Error("destructive = DELETE")
	}
	if !IsDNSWrite("POST", "/zones/"+z+"/dns_records") || IsDNSWrite("GET", "/zones/"+z+"/dns_records") || IsDNSWrite("POST", "/zones/"+z+"/purge_cache") {
		t.Error("dns write detection")
	}
}

func TestAddAdditionalAccountWithScopedToken(t *testing.T) {
	s, _ := setup(t)
	ctx := context.Background()
	first, err := s.Add(ctx, "Personal", tok)
	if err != nil {
		t.Fatal(err)
	}
	accountID := strings.Repeat("a", 32)
	scoped := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/accounts/" + accountID + "/tokens/verify":
			_, _ = w.Write([]byte(`{"success":true}`))
		case "/accounts/" + accountID:
			_, _ = w.Write([]byte(`{"success":true,"result":{"id":"` + accountID + `","name":"Workspace account"}}`))
		default:
			w.WriteHeader(http.StatusForbidden)
		}
	}))
	defer scoped.Close()
	s.Base = scoped.URL
	second, err := s.AddWithAccount(ctx, "Work", tok, accountID)
	if err != nil {
		t.Fatal(err)
	}
	if second.ID == first.ID || len(second.Accounts) != 1 || second.Accounts[0].ID != accountID {
		t.Fatalf("unexpected account: %+v", second)
	}
	connections, err := s.List(ctx)
	if err != nil || len(connections) != 2 {
		t.Fatalf("want two independent connections, got %+v, %v", connections, err)
	}
}

func TestAddSealsTokenAndProxyAddsAuth(t *testing.T) {
	ctx := context.Background()
	s, f := setup(t)
	if _, err := s.Add(ctx, "bad", "wrong-token-0123456789abcdef"); err != ErrBadToken {
		t.Fatalf("a rejected token must not be stored: %v", err)
	}
	if _, err := s.Add(ctx, "x", "short"); err != ErrBadToken {
		t.Fatalf("%v", err)
	}
	a, err := s.Add(ctx, "Personal", tok)
	if err != nil || len(a.Accounts) != 1 {
		t.Fatalf("%+v %v", a, err)
	}
	var raw []byte
	_ = s.DB.QueryRow(`SELECT enc_token FROM cf_accounts WHERE id=?`, a.ID).Scan(&raw)
	if strings.Contains(string(raw), tok) {
		t.Fatal("token must be sealed")
	}
	list, _ := s.List(ctx)
	b, _ := json.Marshal(list)
	if strings.Contains(string(b), tok) || len(list) != 1 {
		t.Fatalf("listing must not carry the token: %s", b)
	}
	code, body, _, err := s.Proxy(ctx, a.ID, "GET", "/zones", "", nil, "")
	if err != nil || code != 200 || !strings.Contains(string(body), "example.com") {
		t.Fatalf("proxy: %d %v %s", code, err, body)
	}
	z := f.ZoneID("example.com")
	if _, _, _, err := s.Proxy(ctx, a.ID, "DELETE", "/zones/"+z, "", nil, ""); err != ErrNotAllowed {
		t.Fatalf("zone delete must be refused before leaving: %v", err)
	}
	if _, _, _, err := s.Proxy(ctx, a.ID, "GET", "/zones", "a=1\r\nX: y", nil, ""); err != ErrNotAllowed {
		t.Fatalf("header injection via query: %v", err)
	}
	if _, _, _, err := s.Proxy(ctx, "nope", "GET", "/zones", "", nil, ""); err != ErrNotFound {
		t.Fatalf("%v", err)
	}
	for _, r := range f.Requests() {
		if strings.HasPrefix(r, "DELETE /zones/") {
			t.Fatalf("refused call reached Cloudflare: %s", r)
		}
	}
	if err := s.Delete(ctx, a.ID); err != nil || s.Delete(ctx, a.ID) != ErrNotFound {
		t.Fatal("delete once")
	}
}

type rec struct {
	mu sync.Mutex
	n  []string
}

func (r *rec) Notify(_ context.Context, kind, _, title, _, _ string) {
	r.mu.Lock()
	r.n = append(r.n, kind+":"+title)
	r.mu.Unlock()
}

func TestWatchAlertsOncePerConditionAndRearms(t *testing.T) {
	ctx := context.Background()
	s, f := setup(t)
	if _, err := s.Add(ctx, "P", tok); err != nil {
		t.Fatal(err)
	}
	n := &rec{}
	s.Watch(ctx, n)
	if len(n.n) != 0 {
		t.Fatalf("healthy: %v", n.n)
	}
	f.SetTunnelStatus("down")
	f.SetPackStatus(f.ZoneID("example.com"), "expired")
	s.Watch(ctx, n)
	s.Watch(ctx, n)
	if len(n.n) != 2 {
		t.Fatalf("each condition alerts once: %v", n.n)
	}
	f.SetTunnelStatus("healthy")
	s.Watch(ctx, n) // clears the tunnel condition
	f.SetTunnelStatus("down")
	s.Watch(ctx, n)
	if len(n.n) != 3 {
		t.Fatalf("a recurrence alerts again: %v", n.n)
	}
}
