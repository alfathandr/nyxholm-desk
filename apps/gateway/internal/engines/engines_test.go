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
		drop := "REVOKE ALL ON DATABASE " + database + " FROM " + role + " CASCADE;"
		for name, ok := range r.provisioned {
			if ok {
				drop += "DROP SCHEMA IF EXISTS " + name + " CASCADE; DROP OWNED BY " + name + "; DROP ROLE " + name + ";"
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
	addAccount(t, st, trader, "1002")
	specs, err := r.Sync(t.Context(), Report{})
	if err != nil {
		t.Fatal(err)
	}
	// Admin gets 1 fallback engine; trader gets 2 isolated engines (one per enabled Exness account).
	if len(specs) != 3 {
		t.Fatalf("expected 3 specs (admin + 2 trader accounts), got %+v", specs)
	}
	byID := map[string]Spec{}
	for _, s := range specs {
		byID[s.ID] = s
	}
	if !byID[admin].AI || byID["acct-1001"].AI || byID["acct-1002"].AI {
		t.Fatalf("AI flag wrong: %+v", specs)
	}
	if byID["acct-1001"].Port == byID["acct-1002"].Port || byID["acct-1001"].Token == byID["acct-1002"].Token {
		t.Fatalf("accounts must have distinct ports and tokens: %+v", specs)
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
	b1, _ := r.Target(owner.WithAccount(owner.With(t.Context(), trader), "acct-1001"))
	b2, _ := r.Target(owner.WithAccount(owner.With(t.Context(), trader), "acct-1002"))
	if a.URL.Host == b1.URL.Host || b1.URL.Host == b2.URL.Host || b1.Token == b2.Token || a.URL.Hostname() != "engine" {
		t.Fatalf("targets: %+v %+v %+v", a, b1, b2)
	}
	// A disabled user keeps the engine, because it guards the open positions.
	if _, err := st.DB.Exec(`UPDATE users SET disabled_at = 1 WHERE id = $1`, trader); err != nil {
		t.Fatal(err)
	}
	if has, _ := r.Has(t.Context(), trader); !has {
		t.Fatal("a disabled user lost the engine")
	}
	// Deleting accounts retires their ports so a new account gets a strictly higher port.
	maxPort := max(byID[admin].Port, max(byID["acct-1001"].Port, byID["acct-1002"].Port))
	_, _ = st.DB.Exec(`DELETE FROM exness_accounts`)
	if specs, _ := r.Sync(t.Context(), Report{}); len(specs) != 1 {
		t.Fatalf("after the last account: %+v", specs)
	}
	addAccount(t, st, idle, "1003")
	addAccount(t, st, trader, "1004")
	specs, _ = r.Sync(t.Context(), Report{})
	for _, s := range specs {
		if s.ID != admin && s.Port <= maxPort {
			t.Fatalf("port reused: maxOld=%d spec=%+v", maxPort, s)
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
	r.provisioned = map[string]bool{SchemaName(specs[0].ID): true, SchemaName(specs[1].ID): true}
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
	findSpec := func(list []Spec, id string) (Spec, bool) {
		for _, s := range list {
			if s.ID == id {
				return s, true
			}
		}
		return Spec{}, false
	}
	specs, _ := r.Sync(t.Context(), Report{})
	goneEng := "acct-1001"
	goneSpec, ok := findSpec(specs, goneEng)
	if len(specs) != 2 || !ok {
		t.Fatalf("specs: %+v", specs)
	}
	conn, err := pgx.Connect(t.Context(), goneSpec.DatabaseURL) // the engine still has its connection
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
		if err := st.DB.QueryRow(`SELECT (SELECT COUNT(*) FROM pg_roles WHERE rolname = $1) + (SELECT COUNT(*) FROM pg_namespace WHERE nspname = $1)`, SchemaName(goneEng)).Scan(&n); err != nil {
			t.Fatal(err)
		}
		return n
	}
	if body := call(`"` + goneEng + `":{"state":"running"}`); strings.Contains(body, r.AccountToken(gone, goneEng)) || left() != 2 {
		t.Fatalf("while the engine still runs its history stays: %d %s", left(), body)
	}
	next := addUser(t, st, "user")
	addAccount(t, st, next, "1002")
	nextEng := "acct-1002"
	specs2, _ := r.Sync(t.Context(), Report{})
	nextSpec, ok := findSpec(specs2, nextEng)
	if !ok || nextSpec.Port == goneSpec.Port {
		t.Fatalf("the port of a running engine was given away: gone=%+v specs2=%+v", goneSpec, specs2)
	}
	if body := call(""); !strings.Contains(body, `"removed":["`+goneEng+`"]`) || left() != 0 {
		t.Fatalf("after it stopped: %d %s", left(), body)
	}
	if body := call(""); !strings.Contains(body, `"removed":[]`) {
		t.Fatalf("only once: %s", body)
	}
	// Delete the highest-port user, wait for deprovision to remove its removed_engines row,
	// and verify the next user still gets a strictly higher port (never reused).
	var forgotten []string
	r.OnRemoved = func(id string) { forgotten = append(forgotten, id) }
	highPort := nextSpec.Port
	if err := st.Tx(t.Context(), func(q *db.Queries) error {
		return errors.Join(q.RetireEngine(t.Context(), next), q.DeleteUser(t.Context(), next))
	}); err != nil {
		t.Fatal(err)
	}
	if body := call(""); !strings.Contains(body, `"removed":["`+nextEng+`"]`) {
		t.Fatalf("deprovision highest: %s", body)
	}
	if len(forgotten) != 1 || forgotten[0] != nextEng {
		t.Fatalf("OnRemoved not called: %v", forgotten)
	}
	third := addUser(t, st, "user")
	addAccount(t, st, third, "1003")
	specs3, _ := r.Sync(t.Context(), Report{})
	thirdSpec, ok := findSpec(specs3, "acct-1003")
	if len(specs3) != 2 || !ok || thirdSpec.Port <= highPort {
		t.Fatalf("port reused after deprovision: old=%d new=%+v", highPort, specs3)
	}
}

func TestTokensAndSupervisor(t *testing.T) {
	r, st := newRegistry(t)
	admin := addUser(t, st, "admin")
	if id, ok := r.Identify(r.Token(admin)); !ok || id != admin {
		t.Fatalf("identify: %q %v", id, ok)
	}
	if uid, aid, ok := r.IdentifyEngine(r.AccountToken(admin, "acct-1001")); !ok || uid != admin || aid != "acct-1001" {
		t.Fatalf("identify engine: %q %q %v", uid, aid, ok)
	}
	other := "someone"
	for _, bad := range []string{"", admin, admin + ".", other + strings.TrimPrefix(r.Token(admin), admin), admin + ":." + "abc", supervisorToken} {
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
	w = call(supervisorToken, `{"engines":{"`+admin+`":{"state":"running","rssBytes":7,"restarts":2,"uptimeSeconds":60,
	  "feed":{"status":"connected","reconnects":3,"priceAgeSeconds":1}}},"availableBytes":9,"maxEngineBytes":512}`)
	list, rep, fresh, err := r.Overview(t.Context())
	if err != nil || w.Code != 200 || !fresh || rep.AvailableBytes != 9 || rep.MaxEngineBytes != 512 || len(list) != 1 {
		t.Fatalf("overview: %+v %+v %v %v", list, rep, fresh, err)
	}
	if e := list[0]; e.UserName == "" || e.AccountAlias != "" || e.UptimeSeconds != 60 || e.Feed == nil || e.Feed.Reconnects != 3 || *e.Feed.PriceAgeSeconds != 1 {
		t.Fatalf("overview row: %+v", e)
	}
	if s, free := r.Status(admin); s.State != StateRunning || s.RSSBytes != 7 || s.Restarts != 2 || free != 9 {
		t.Fatalf("status: %+v %d", s, free)
	}
	r.now = func() time.Time { return time.Now().Add(time.Minute) }
	if s, _ := r.Status(admin); s.State != StateUnknown {
		t.Fatalf("an old report must not count: %+v", s)
	}
	if list, _, fresh, err := r.Overview(t.Context()); err != nil || fresh || list[0].State != StateUnknown || list[0].Feed != nil {
		t.Fatalf("overview of an old report: %+v %v %v", list, fresh, err)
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
