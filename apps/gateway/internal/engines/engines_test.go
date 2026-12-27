package engines

import (
	"bytes"
	"context"
	"crypto/rand"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/pgtest"
)

const supervisorToken = "supervisor-token-with-32-characters"

// newRegistry uses a provisioning user with exactly the rights deploy/scripts/buat-skema.sh gives it.
func newRegistry(t *testing.T) (*Registry, *store.Store) {
	t.Helper()
	st, err := store.Open(t.Context(), pgtest.URL(t))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	u, _ := url.Parse(pgtest.Server())
	role, database := "penyedia_"+strings.ToLower(rand.Text()[:12]), strings.TrimPrefix(u.Path, "/")
	pgtest.Exec(t, "CREATE ROLE "+role+" LOGIN CREATEROLE PASSWORD 'uji'; GRANT CONNECT, CREATE ON DATABASE "+database+" TO "+role+" WITH GRANT OPTION")
	u.User = url.UserPassword(role, "uji")
	r, err := New(st.DB, Config{KEK: bytes.Repeat([]byte{3}, 32), Host: "engine", ProvisionURL: u.String(), SupervisorToken: supervisorToken}, slog.New(slog.DiscardHandler))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		ids, _ := r.Owners(context.Background())
		drop := "REVOKE ALL ON DATABASE " + database + " FROM " + role + " CASCADE;"
		for _, id := range ids {
			if r.provisioned[id] {
				n := SchemaName(id)
				drop += "DROP SCHEMA IF EXISTS " + n + " CASCADE; DROP OWNED BY " + n + "; DROP ROLE " + n + ";"
			}
		}
		pgtest.Exec(t, drop+"DROP OWNED BY "+role+"; DROP ROLE "+role)
	})
	return r, st
}

func addUser(t *testing.T, st *store.Store, role string) string {
	t.Helper()
	id := "u" + strings.ToLower(rand.Text()[:16])
	if _, err := st.DB.Exec(`INSERT INTO users (id, email, name, role, password_hash, created_at) VALUES ($1, $1, '', $2, '', 0)`, id, role); err != nil {
		t.Fatal(err)
	}
	return id
}

func addAccount(t *testing.T, st *store.Store, userID, number string) {
	t.Helper()
	if _, err := st.DB.Exec(`INSERT INTO exness_accounts (id, alias, account_id, sealed_api_key, sealed_api_secret, created_at, updated_at, user_id)
 VALUES ($1, 'x', $2, '', '', 0, 0, $3)`, "acct-"+number, number, userID); err != nil {
		t.Fatal(err)
	}
}

func TestWhoGetsAnEngine(t *testing.T) {
	r, st := newRegistry(t)
	admin, idle, trader := addUser(t, st, "admin"), addUser(t, st, "user"), addUser(t, st, "user")
	addAccount(t, st, trader, "1001")
	specs, err := r.Sync(t.Context(), Report{})
	if err != nil {
		t.Fatal(err)
	}
	if len(specs) != 2 || specs[0].ID != admin || !specs[0].AI || specs[1].ID != trader || specs[1].AI {
		t.Fatalf("specs: %+v", specs)
	}
	if has, _ := r.Has(t.Context(), idle); has {
		t.Fatal("a user without an account has no engine")
	}
	if _, err := r.Target(owner.With(t.Context(), idle)); !errors.Is(err, ErrNone) {
		t.Fatalf("target without engine: %v", err)
	}
	if _, err := r.Target(t.Context()); !errors.Is(err, ErrNone) {
		t.Fatalf("target without owner: %v", err)
	}
	a, _ := r.Target(owner.With(t.Context(), admin))
	b, _ := r.Target(owner.With(t.Context(), trader))
	if a.URL.Host == b.URL.Host || a.Token == b.Token || a.URL.Hostname() != "engine" {
		t.Fatalf("targets: %+v %+v", a, b)
	}
	// A disabled user keeps the engine, because it guards the open positions.
	if _, err := st.DB.Exec(`UPDATE users SET disabled_at = 1 WHERE id = $1`, trader); err != nil {
		t.Fatal(err)
	}
	if has, _ := r.Has(t.Context(), trader); !has {
		t.Fatal("a disabled user lost the engine")
	}
	// The port stays the same after the last account is gone and a new one comes.
	port := specs[1].Port
	_, _ = st.DB.Exec(`DELETE FROM exness_accounts`)
	if specs, _ := r.Sync(t.Context(), Report{}); len(specs) != 1 {
		t.Fatalf("after the last account: %+v", specs)
	}
	addAccount(t, st, idle, "1002")
	addAccount(t, st, trader, "1003")
	specs, _ = r.Sync(t.Context(), Report{})
	for _, s := range specs {
		if (s.ID == trader) != (s.Port == port) {
			t.Fatalf("port reused: %+v", specs)
		}
	}
}

func TestEachEngineReachesOnlyItsSchema(t *testing.T) {
	r, st := newRegistry(t)
	addUser(t, st, "admin")
	addAccount(t, st, addUser(t, st, "user"), "1001")
	specs, err := r.Sync(t.Context(), Report{})
	if err != nil {
		t.Fatal(err)
	}
	open := func(raw string) *pgx.Conn {
		c, err := pgx.Connect(t.Context(), raw)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = c.Close(context.Background()) })
		return c
	}
	a, b := open(specs[0].DatabaseURL), open(specs[1].DatabaseURL)
	for _, c := range []*pgx.Conn{a, b} {
		if _, err := c.Exec(t.Context(), `CREATE TABLE t (v TEXT); INSERT INTO t VALUES (current_user)`); err != nil {
			t.Fatal(err)
		}
	}
	var v string
	if err := b.QueryRow(t.Context(), `SELECT v FROM t`).Scan(&v); err != nil || v != SchemaName(specs[1].ID) {
		t.Fatalf("own table: %q %v", v, err)
	}
	if err := b.QueryRow(t.Context(), `SELECT v FROM `+SchemaName(specs[0].ID)+`.t`).Scan(&v); err == nil {
		t.Fatal("an engine read the schema of another user")
	}
	provisioner := open(r.provisionURL)
	if err := provisioner.QueryRow(t.Context(), `SELECT v FROM `+SchemaName(specs[0].ID)+`.t`).Scan(&v); err == nil {
		t.Fatal("the provisioning user read an engine schema")
	}
	// A restarted gateway repeats the setup and keeps the data.
	r.provisioned = map[string]bool{}
	if _, err := r.Sync(t.Context(), Report{}); err != nil {
		t.Fatal(err)
	}
	if err := open(specs[0].DatabaseURL).QueryRow(t.Context(), `SELECT v FROM t`).Scan(&v); err != nil {
		t.Fatal(err)
	}
	r.provisioned = map[string]bool{specs[0].ID: true, specs[1].ID: true}
}

func TestTheHistoryOfADeletedUserGoes(t *testing.T) {
	r, st := newRegistry(t)
	addUser(t, st, "admin")
	gone := addUser(t, st, "user")
	addAccount(t, st, gone, "1001")
	call := func(engines string) string {
		t.Helper()
		req := httptest.NewRequest("POST", "/", strings.NewReader(`{"engines":{`+engines+`}}`))
		req.Header.Set("Authorization", "Bearer "+supervisorToken)
		w := httptest.NewRecorder()
		if r.ServeHTTP(w, req); w.Code != 200 {
			t.Fatalf("sync: %d %s", w.Code, w.Body)
		}
		return w.Body.String()
	}
	call("")
	specs, _ := r.Sync(t.Context(), Report{})
	if len(specs) != 2 || specs[1].ID != gone {
		t.Fatalf("specs: %+v", specs)
	}
	conn, err := pgx.Connect(t.Context(), specs[1].DatabaseURL) // the engine still has its connection
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close(context.Background()) })
	if _, err := conn.Exec(t.Context(), `CREATE TABLE t (v TEXT)`); err != nil {
		t.Fatal(err)
	}
	if err := st.Tx(t.Context(), func(q *db.Queries) error {
		return errors.Join(q.RetireEngine(t.Context(), gone), q.DeleteUser(t.Context(), gone))
	}); err != nil {
		t.Fatal(err)
	}
	left := func() (n int) {
		if err := st.DB.QueryRow(`SELECT (SELECT COUNT(*) FROM pg_roles WHERE rolname = $1) + (SELECT COUNT(*) FROM pg_namespace WHERE nspname = $1)`, SchemaName(gone)).Scan(&n); err != nil {
			t.Fatal(err)
		}
		return n
	}
	if body := call(`"` + gone + `":{"state":"running"}`); strings.Contains(body, r.Token(gone)) || left() != 2 {
		t.Fatalf("while the engine still runs its history stays: %d %s", left(), body)
	}
	next := addUser(t, st, "user")
	addAccount(t, st, next, "1002")
	specs2, _ := r.Sync(t.Context(), Report{})
	if specs2[1].Port == specs[1].Port {
		t.Fatal("the port of a running engine was given away")
	}
	if body := call(""); !strings.Contains(body, `"removed":["`+gone+`"]`) || left() != 0 {
		t.Fatalf("after it stopped: %d %s", left(), body)
	}
	if body := call(""); !strings.Contains(body, `"removed":[]`) {
		t.Fatalf("only once: %s", body)
	}
	// Delete the highest-port user, wait for deprovision to remove its removed_engines row,
	// and verify the next user still gets a strictly higher port (never reused).
	var forgotten []string
	r.OnRemoved = func(id string) { forgotten = append(forgotten, id) }
	highPort := specs2[1].Port
	if err := st.Tx(t.Context(), func(q *db.Queries) error {
		return errors.Join(q.RetireEngine(t.Context(), next), q.DeleteUser(t.Context(), next))
	}); err != nil {
		t.Fatal(err)
	}
	if body := call(""); !strings.Contains(body, `"removed":["`+next+`"]`) {
		t.Fatalf("deprovision highest: %s", body)
	}
	if len(forgotten) != 1 || forgotten[0] != next {
		t.Fatalf("OnRemoved not called: %v", forgotten)
	}
	third := addUser(t, st, "user")
	addAccount(t, st, third, "1003")
	specs3, _ := r.Sync(t.Context(), Report{})
	if len(specs3) != 2 || specs3[1].Port <= highPort {
		t.Fatalf("port reused after deprovision: old=%d new=%+v", highPort, specs3)
	}
}

func TestTokensAndSupervisor(t *testing.T) {
	r, st := newRegistry(t)
	admin := addUser(t, st, "admin")
	if id, ok := r.Identify(r.Token(admin)); !ok || id != admin {
		t.Fatalf("identify: %q %v", id, ok)
	}
	other := "someone"
	for _, bad := range []string{"", admin, admin + ".", other + strings.TrimPrefix(r.Token(admin), admin), supervisorToken} {
		if id, ok := r.Identify(bad); ok {
			t.Errorf("%q is accepted as %q", bad, id)
		}
	}
	call := func(token, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest("POST", "/", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		r.ServeHTTP(w, req)
		return w
	}
	if w := call(r.Token(admin), `{}`); w.Code != http.StatusUnauthorized {
		t.Fatalf("an engine token must not list engines: %d", w.Code)
	}
	if w := call(supervisorToken, `nonsense`); w.Code != http.StatusBadRequest {
		t.Fatalf("bad body: %d", w.Code)
	}
	if s, _ := r.Status(admin); s.State != StateUnknown {
		t.Fatalf("before a report: %+v", s)
	}
	w := call(supervisorToken, `{"engines":{"`+admin+`":{"state":"running","rssBytes":7,"restarts":2}},"availableBytes":9}`)
	if w.Code != 200 || !strings.Contains(w.Body.String(), `"token":"`+r.Token(admin)+`"`) {
		t.Fatalf("sync: %d %s", w.Code, w.Body)
	}
	if s, free := r.Status(admin); s.State != StateRunning || s.RSSBytes != 7 || s.Restarts != 2 || free != 9 {
		t.Fatalf("status: %+v %d", s, free)
	}
	r.now = func() time.Time { return time.Now().Add(time.Minute) }
	if s, _ := r.Status(admin); s.State != StateUnknown {
		t.Fatalf("an old report must not count: %+v", s)
	}
}

func TestWaitReadyReportsMissingMemory(t *testing.T) {
	r, st := newRegistry(t)
	id := addUser(t, st, "admin")
	ctx := owner.With(t.Context(), id)
	down := func(context.Context) error { return errors.New("down") }
	if err := r.WaitReady(ctx, down, 50*time.Millisecond); !errors.Is(err, ErrNotReady) {
		t.Fatalf("not ready: %v", err)
	}
	if _, err := r.Sync(ctx, Report{Engines: map[string]Status{id: {State: StateNoMemory}}}); err != nil {
		t.Fatal(err)
	}
	if err := r.WaitReady(ctx, down, time.Minute); !errors.Is(err, ErrNoMemory) {
		t.Fatalf("no memory: %v", err)
	}
	if _, err := r.Target(ctx); !errors.Is(err, ErrNoMemory) {
		t.Fatalf("a request must say why the engine is off: %v", err)
	}
	if err := r.WaitReady(ctx, func(context.Context) error { return nil }, time.Minute); err != nil {
		t.Fatal(err)
	}
}
