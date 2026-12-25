package monitor

import (
	"context"
	"crypto/tls"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/objstore"
)

func TestValidateUptime(t *testing.T) {
	good := UptimeConfig{URL: "https://example.com", Enabled: true}
	if err := ValidateUptime(&good); err != nil || good.Method != "GET" || good.IntervalMin != 5 || good.TimeoutSec != 10 || good.KeywordMode != "present" {
		t.Fatalf("defaults: %+v %v", good, err)
	}
	for _, u := range []string{"ftp://x.com", "https://", "javascript:alert(1)", "https://user:pw@x.com", "not a url", ""} {
		c := UptimeConfig{URL: u}
		if ValidateUptime(&c) == nil {
			t.Errorf("must reject %q", u)
		}
	}
	c := UptimeConfig{URL: "https://x.com", Headers: map[string]string{"X": "a\r\nInjected: 1"}}
	if ValidateUptime(&c) == nil {
		t.Error("header injection")
	}
}

func TestRunCheckOutcomesAndTimings(t *testing.T) {
	var slow atomic.Bool
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/ok":
			_, _ = w.Write([]byte("hello nyxholm world"))
		case "/500":
			w.WriteHeader(500)
		case "/redir":
			http.Redirect(w, r, "/ok", http.StatusFound)
		case "/hdr":
			if r.Header.Get("X-Token") != "s3" {
				w.WriteHeader(403)
			}
		case "/slow":
			slow.Store(true)
			time.Sleep(2 * time.Second)
		}
	}))
	defer srv.Close()
	mk := func(path string, f func(*UptimeConfig)) CheckResult {
		c := UptimeConfig{URL: srv.URL + path, Method: "GET", TimeoutSec: 1, KeywordMode: "present"}
		if f != nil {
			f(&c)
		}
		return RunCheck(context.Background(), c, true, nil)
	}
	if r := mk("/ok", nil); !r.OK || r.Status != 200 || r.TotalMS < 0 || r.IP != "127.0.0.1" {
		t.Fatalf("ok: %+v", r)
	}
	if r := mk("/redir", nil); !r.OK {
		t.Fatalf("redirect followed: %+v", r)
	}
	if r := mk("/500", nil); r.OK || r.Err != "status_500" {
		t.Fatalf("500: %+v", r)
	}
	if r := mk("/500", func(c *UptimeConfig) { c.ExpectStatus = []int{500} }); !r.OK {
		t.Fatalf("expected status 500: %+v", r)
	}
	if r := mk("/ok", func(c *UptimeConfig) { c.Keyword = "nyxholm" }); !r.OK {
		t.Fatalf("keyword present: %+v", r)
	}
	if r := mk("/ok", func(c *UptimeConfig) { c.Keyword = "missing" }); r.OK || r.Err != "keyword" {
		t.Fatalf("keyword missing: %+v", r)
	}
	if r := mk("/ok", func(c *UptimeConfig) { c.Keyword, c.KeywordMode = "error", "absent" }); !r.OK {
		t.Fatalf("keyword absent: %+v", r)
	}
	if r := mk("/hdr", func(c *UptimeConfig) { c.Headers = map[string]string{"X-Token": "s3"} }); !r.OK {
		t.Fatalf("custom header: %+v", r)
	}
	if r := mk("/slow", nil); r.OK || r.Err != "timeout" {
		t.Fatalf("timeout: %+v", r)
	}
	// Without the loopback allowance the destination is refused: no probing the gateway's own network.
	c := UptimeConfig{URL: srv.URL + "/ok", Method: "GET", TimeoutSec: 2}
	if r := RunCheck(context.Background(), c, false, nil); r.OK || r.Err != "blocked" {
		t.Fatalf("loopback must be blocked: %+v", r)
	}
}

func TestRunCheckReadsCertificate(t *testing.T) {
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte("ok")) }))
	defer srv.Close()
	pool := srv.Client().Transport.(*http.Transport).TLSClientConfig
	r := RunCheck(context.Background(), UptimeConfig{URL: srv.URL, Method: "GET", TimeoutSec: 3}, true, func() *tls.Config { return pool })
	if !r.OK || r.CertExp == 0 || r.TLSMS < 0 {
		t.Fatalf("tls: %+v", r)
	}
	// An untrusted certificate is a failed check, never silently accepted.
	if r := RunCheck(context.Background(), UptimeConfig{URL: srv.URL, Method: "GET", TimeoutSec: 3}, true, nil); r.OK || r.Err != "tls" {
		t.Fatalf("untrusted: %+v", r)
	}
}

func TestUptimeIncidentLifecycleWithConfirmation(t *testing.T) {
	svc, db := newSvc(t)
	var up atomic.Bool
	up.Store(true)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		if !up.Load() {
			w.WriteHeader(503)
		}
	}))
	defer srv.Close()
	u := NewUptime(db, svc.Notifier)
	u.AllowLoopback, u.Recheck = true, 50*time.Millisecond
	ctx := context.Background()
	c, err := u.Save(ctx, UptimeConfig{Name: "site", URL: srv.URL, Enabled: false})
	if err != nil {
		t.Fatal(err)
	}
	if r := u.CheckOnce(ctx, c); !r.OK {
		t.Fatal("up")
	}
	up.Store(false)
	r := u.CheckOnce(ctx, c)
	if r.OK {
		t.Fatal("down confirmed after a second failure")
	}
	var n int
	_ = db.QueryRow(`SELECT COUNT(*) FROM up_checks WHERE monitor_id=? AND ok=0`, c.ID).Scan(&n)
	if n < 1 {
		t.Fatalf("failures recorded: %d", n)
	}
	inc, _ := u.Incidents(ctx, c.ID, 10)
	if len(inc) != 1 || inc[0].Ended != 0 {
		t.Fatalf("one open incident: %+v", inc)
	}
	list, err := u.List(ctx)
	if err != nil || len(list) != 1 || list[0].IncidentID != inc[0].ID {
		t.Fatalf("list must identify the active incident: %+v, %v", list, err)
	}
	_ = db.QueryRow(`SELECT COUNT(*) FROM notifications WHERE title LIKE '%is down%'`).Scan(&n)
	if n != 1 {
		t.Fatalf("one down alert: %d", n)
	}
	u.CheckOnce(ctx, c) // still down: no second incident, no spam
	if inc, _ = u.Incidents(ctx, c.ID, 10); len(inc) != 1 {
		t.Fatal("no duplicate incident")
	}
	up.Store(true)
	time.Sleep(1100 * time.Millisecond) // distinct timestamp for the recovery check
	u.CheckOnce(ctx, c)
	if inc, _ = u.Incidents(ctx, c.ID, 10); len(inc) != 1 || inc[0].Ended == 0 {
		t.Fatalf("incident closed: %+v", inc)
	}
	_ = db.QueryRow(`SELECT COUNT(*) FROM notifications WHERE severity='success'`).Scan(&n)
	if n != 1 {
		t.Fatalf("recovery alert: %d", n)
	}
	list, _ = u.List(ctx)
	if len(list) != 1 || !list[0].Up || list[0].Uptime24h <= 0 || list[0].Uptime24h >= 100 || list[0].Incidents != 0 || list[0].IncidentID != "" {
		t.Fatalf("list: %+v", list)
	}
	if err := u.Delete(ctx, c.ID); err != nil {
		t.Fatal(err)
	}
	if list, _ = u.List(ctx); len(list) != 0 {
		t.Fatal("delete")
	}
}

func TestUptimeSchedulerRuns(t *testing.T) {
	svc, db := newSvc(t)
	srv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	defer srv.Close()
	u := NewUptime(db, svc.Notifier)
	u.AllowLoopback, u.TickOverride = true, 100*time.Millisecond
	ctx, cancel := context.WithCancel(context.Background())
	u.root = ctx
	if _, err := u.Save(ctx, UptimeConfig{Name: "s", URL: srv.URL, Enabled: true}); err != nil {
		t.Fatal(err)
	}
	waitFor(t, 5*time.Second, func() bool {
		var n int
		_ = db.QueryRow(`SELECT COUNT(*) FROM up_checks`).Scan(&n)
		return n >= 1
	})
	cancel()
	u.Wait()
}

func TestBackupStatuses(t *testing.T) {
	svc, db := newSvc(t)
	store := objstore.NewMemory()
	b := NewBackups(db, store, svc.Notifier)
	now := time.Unix(1_800_000_000, 0)
	b.Now = func() time.Time { return now }
	ctx := context.Background()
	src, err := b.Save(ctx, BackupSource{Name: "pg", Prefix: "backups/pg/", Schedule: "daily", MinSize: 10})
	if err != nil {
		t.Fatal(err)
	}
	put := func(key string, data []byte, age time.Duration) {
		_ = store.Put(ctx, key, data)
		store.SetModified(key, now.Add(-age))
	}
	if st := b.Evaluate(ctx, src); st.Status != BackupFailed {
		t.Fatalf("no files: %+v", st)
	}
	big := append([]byte{0x1f, 0x8b}, make([]byte, 1000)...)
	put("backups/pg/1.gz", big, 30*time.Hour)
	put("backups/pg/2.gz", big, 6*time.Hour)
	if st := b.Evaluate(ctx, src); st.Status != BackupOK || st.LastKey != "backups/pg/2.gz" || len(st.History) < 1 {
		t.Fatalf("ok: %+v", st)
	}
	put("backups/pg/3.gz", big[:100], 1*time.Hour) // size dropped by > 50%
	if st := b.Evaluate(ctx, src); st.Status != BackupSuspicious || !strings.Contains(st.Reason, "50%") {
		t.Fatalf("dropped: %+v", st)
	}
	put("backups/pg/3.gz", []byte("tiny"), 1*time.Hour)
	if st := b.Evaluate(ctx, src); st.Status != BackupSuspicious {
		t.Fatalf("below minimum: %+v", st)
	}
	_ = store.Delete(ctx, "backups/pg/3.gz")
	_ = store.Delete(ctx, "backups/pg/2.gz")
	put("backups/pg/1.gz", big, 30*time.Hour)
	if st := b.Evaluate(ctx, src); st.Status != BackupLate {
		t.Fatalf("late: %+v", st)
	}
	// Header validation (BAK-05).
	src.Validate = true
	put("backups/pg/4.gz", append([]byte("not-a-dump"), make([]byte, 1000)...), 1*time.Hour)
	if st := b.Evaluate(ctx, src); st.Status != BackupSuspicious || !strings.Contains(st.Reason, "header") {
		t.Fatalf("header: %+v", st)
	}
	put("backups/pg/4.gz", append([]byte("PGDMP"), make([]byte, 1000)...), 1*time.Hour)
	if st := b.Evaluate(ctx, src); st.Status != BackupOK {
		t.Fatalf("pgdump header: %+v", st)
	}
	// Alerts fire once and recover.
	put("backups/pg/4.gz", []byte("x"), 1*time.Hour)
	_, _ = b.Check(ctx)
	_, _ = b.Check(ctx)
	var n int
	_ = db.QueryRow(`SELECT COUNT(*) FROM notifications WHERE kind='backup' AND severity='danger'`).Scan(&n)
	if n != 1 {
		t.Fatalf("one backup alert: %d", n)
	}
	put("backups/pg/4.gz", append([]byte("PGDMP"), make([]byte, 1000)...), 1*time.Hour)
	_, _ = b.Check(ctx)
	_ = db.QueryRow(`SELECT COUNT(*) FROM notifications WHERE kind='backup' AND severity='success'`).Scan(&n)
	if n != 1 {
		t.Fatalf("recovery: %d", n)
	}
	if _, err := b.Save(ctx, BackupSource{Name: "", Prefix: "x"}); err == nil {
		t.Fatal("name required")
	}
}

func TestDomainsRDAP(t *testing.T) {
	svc, db := newSvc(t)
	exp := time.Now().Add(10 * 24 * time.Hour).UTC().Format(time.RFC3339)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.Contains(r.URL.Path, "bad.example") {
			w.WriteHeader(404)
			return
		}
		_, _ = w.Write([]byte(`{"events":[{"eventAction":"registration","eventDate":"2020-01-01T00:00:00Z"},{"eventAction":"expiration","eventDate":"` + exp + `"}]}`))
	}))
	defer srv.Close()
	d := NewDomains(db, srv.Client(), svc.Notifier)
	d.URL = func(dom string) string { return srv.URL + "/domain/" + dom }
	ctx := context.Background()
	if err := d.Add(ctx, "Example.COM"); err != nil {
		t.Fatal(err)
	}
	if err := d.Add(ctx, "bad..domain"); err == nil {
		t.Fatal("invalid domain")
	}
	if err := d.Add(ctx, "bad.example"); err == nil {
		t.Fatal("RDAP 404 surfaces as an error")
	}
	list, _ := d.List(ctx)
	if len(list) < 1 || list[0].Domain != "example.com" || list[0].Days < 9 || list[0].Days > 10 || !strings.HasPrefix(list[0].RenewURL, "https://") {
		t.Fatalf("list: %+v", list)
	}
	var n int
	_ = db.QueryRow(`SELECT COUNT(*) FROM notifications WHERE kind='domain'`).Scan(&n)
	if n != 1 { // 10 days: inside the 14 and 30 day windows? only the 14-day band (7..14) is active
		t.Fatalf("one domain alert, got %d", n)
	}
	if RDAPURL("kopi.id") != "https://rdap.pandi.id/rdap/domain/kopi.id" || !strings.HasPrefix(RDAPURL("a.com"), "https://rdap.org/") {
		t.Fatal("rdap endpoint selection")
	}
	if _, err := ParseRDAPExpiry([]byte(`{"events":[]}`)); err == nil {
		t.Fatal("no expiration")
	}
}
