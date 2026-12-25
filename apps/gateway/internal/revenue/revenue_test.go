package revenue

import (
	"context"
	"encoding/base64"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

// fakeMidtrans serves /v2/{order}/status for orders it knows and records every request it receives.
type fakeMidtrans struct {
	mu     sync.Mutex
	orders map[string]string // order -> JSON body
	key    string
	reqs   []string
	srv    *httptest.Server
}

func newFake(t *testing.T, key string) *fakeMidtrans {
	f := &fakeMidtrans{orders: map[string]string{}, key: key}
	f.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		f.reqs = append(f.reqs, r.Method+" "+r.URL.Path)
		want := "Basic " + base64.StdEncoding.EncodeToString([]byte(f.key+":"))
		if r.Header.Get("Authorization") != want {
			w.WriteHeader(401)
			_, _ = w.Write([]byte(`{"status_code":"401","status_message":"Unauthorized"}`))
			return
		}
		id := strings.TrimSuffix(strings.TrimPrefix(r.URL.Path, "/v2/"), "/status")
		if b, ok := f.orders[id]; ok {
			_, _ = w.Write([]byte(b))
			return
		}
		_, _ = w.Write([]byte(`{"status_code":"404","status_message":"Transaction doesn't exist."}`))
	}))
	t.Cleanup(f.srv.Close)
	return f
}

func (f *fakeMidtrans) set(order, status, ptype, amount, when string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.orders[order] = fmt.Sprintf(`{"status_code":"200","transaction_id":"tx-%s","order_id":%q,"gross_amount":%q,"payment_type":%q,"transaction_time":%q,"transaction_status":%q,"fraud_status":"accept"}`, order, order, amount, ptype, when, status)
}

func newSvc(t *testing.T, f *fakeMidtrans, now time.Time) *Service {
	t.Helper()
	st, err := store.Open(context.Background(), t.TempDir()+"/r.db")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	env, err := crypto.NewEnvelope(make([]byte, 32))
	if err != nil {
		t.Fatal(err)
	}
	s := New(st.DB, env, nil, nil)
	s.Now = func() time.Time { return now }
	s.BaseProduction, s.BaseSandbox = f.srv.URL, f.srv.URL
	return s
}

var now = time.Date(2026, 3, 11, 5, 0, 0, 0, time.UTC) // Wed 12:00 WIB

func TestClientOnlyAllowsReadOnlyStatusPaths(t *testing.T) {
	f := newFake(t, "key-123456")
	c := &Client{Base: f.srv.URL, Key: "key-123456"}
	for _, p := range []string{"/v2/abc/cancel", "/v2/abc/refund", "/v2/abc/expire", "/v1/payment-links", "/v2/../x/status", "/v2/a b/status", "/v2/abc/status?x=1", "/charge"} {
		if _, _, err := c.get(context.Background(), p); err != ErrNotAllowed {
			t.Fatalf("%q must be refused, got %v", p, err)
		}
	}
	if len(f.reqs) != 0 {
		t.Fatalf("nothing must reach Midtrans: %v", f.reqs)
	}
	if _, _, err := (&Client{Base: "http://example.com", Key: "k"}).get(context.Background(), "/v2/a/status"); err != ErrNotAllowed {
		t.Fatal("plain http to a remote host must be refused")
	}
	f.set("INV-1", "settlement", "qris", "150000.00", "2026-03-10 09:30:00")
	tx, err := c.Status(context.Background(), "INV-1")
	if err != nil || tx.Amount != 150000 || tx.Status != "settlement" || tx.PaymentType != "qris" {
		t.Fatalf("%+v %v", tx, err)
	}
	if tx.CreatedAt.UTC().Hour() != 2 { // 09:30 WIB = 02:30 UTC
		t.Fatalf("times are WIB: %v", tx.CreatedAt.UTC())
	}
	for _, r := range f.reqs {
		if !strings.HasPrefix(r, "GET ") {
			t.Fatalf("only GET: %s", r)
		}
	}
	if _, err := c.Status(context.Background(), "missing"); err != ErrNotFound {
		t.Fatalf("not found: %v", err)
	}
	if _, err := (&Client{Base: f.srv.URL, Key: "wrong-key-1"}).Status(context.Background(), "INV-1"); err != ErrAuth {
		t.Fatalf("auth: %v", err)
	}
}

func TestConnectStoresKeySealedAndTestsIt(t *testing.T) {
	ctx := context.Background()
	f := newFake(t, "good-key-123")
	s := newSvc(t, f, now)
	if err := s.Connect(ctx, "bad-key-1234", false); err != ErrAuth {
		t.Fatalf("a key that cannot read must be refused: %v", err)
	}
	if i, _ := s.Info(ctx); i.Connected {
		t.Fatal("nothing stored on failure")
	}
	if err := s.Connect(ctx, "good-key-123", true); err != nil {
		t.Fatal(err)
	}
	i, _ := s.Info(ctx)
	if !i.Connected || !i.Sandbox {
		t.Fatalf("%+v", i)
	}
	var raw []byte
	_ = s.DB.QueryRow(`SELECT v FROM rev_kv WHERE k='conn'`).Scan(&raw)
	if strings.Contains(string(raw), "good-key-123") {
		t.Fatal("the key must be sealed at rest")
	}
	if err := s.Test(ctx); err != nil {
		t.Fatal(err)
	}
	if err := s.Disconnect(ctx, false); err != nil {
		t.Fatal(err)
	}
	if err := s.Test(ctx); err != ErrNotConnected {
		t.Fatalf("%v", err)
	}
}

func TestIngestNotifySyncAndSummary(t *testing.T) {
	ctx := context.Background()
	f := newFake(t, "good-key-123")
	s := newSvc(t, f, now)
	if err := s.Ingest(ctx, "A"); err != ErrNotConnected {
		t.Fatalf("%v", err)
	}
	if err := s.Connect(ctx, "good-key-123", false); err != nil {
		t.Fatal(err)
	}
	f.set("A", "settlement", "qris", "100000", "2026-03-11 08:00:00")         // today
	f.set("B", "settlement", "bank_transfer", "50000", "2026-03-09 10:00:00") // this week (Mon)
	f.set("C", "pending", "gopay", "70000", "2026-03-11 09:00:00")
	f.set("D", "expire", "bank_transfer", "30000", "2026-03-10 09:00:00")
	f.set("E", "settlement", "credit_card", "200000", "2026-01-20 09:00:00") // previous period of a 30d window
	for _, id := range []string{"A", "B", "C", "D", "E"} {
		if err := s.Notify(ctx, id); err != nil {
			t.Fatal(id, err)
		}
	}
	if err := s.Ingest(ctx, "../etc"); err != ErrBadOrder {
		t.Fatalf("%v", err)
	}
	sum, err := s.Summary(ctx, 7)
	if err != nil {
		t.Fatal(err)
	}
	if sum.Today != 100000 || sum.Week != 150000 || sum.Month != 150000 || sum.Revenue != 150000 || sum.Count != 2 {
		t.Fatalf("%+v", sum)
	}
	if sum.Pending != 1 || sum.Expired != 1 || sum.SuccessRate < 0.66 || sum.SuccessRate > 0.67 {
		t.Fatalf("counters %+v", sum)
	}
	if len(sum.Series) != 7 || sum.Series[6].Date != "2026-03-11" || sum.Series[6].Revenue != 100000 {
		t.Fatalf("series %+v", sum.Series)
	}
	if len(sum.ByMethod) != 2 || sum.ByMethod[0].Method != "qris" || sum.ByMethod[1].Method != "va" {
		t.Fatalf("methods %+v", sum.ByMethod)
	}
	if len(sum.Recent) != 4 || sum.Recent[0].OrderID != "C" {
		t.Fatalf("recent %+v", sum.Recent)
	}
	s30, _ := s.Summary(ctx, 30)
	if s30.PrevRevenue != 200000 {
		t.Fatalf("comparison period: %+v", s30)
	}

	// Sync re-checks pending orders: C settles.
	f.set("C", "settlement", "gopay", "70000", "2026-03-11 09:00:00")
	n, err := s.Sync(ctx)
	if err != nil || n != 1 {
		t.Fatalf("sync %d %v", n, err)
	}
	if sum, _ = s.Summary(ctx, 7); sum.Today != 170000 || sum.Pending != 0 {
		t.Fatalf("after sync %+v", sum)
	}
	if i, _ := s.Info(ctx); i.LastSync == 0 || i.Orders != 5 || i.LastError != "" {
		t.Fatalf("%+v", i)
	}
	// The key never leaves via anything but GET.
	for _, r := range f.reqs {
		if !strings.HasPrefix(r, "GET /v2/") {
			t.Fatalf("unexpected request %s", r)
		}
	}
	if err := s.Disconnect(ctx, true); err != nil {
		t.Fatal(err)
	}
	if i, _ := s.Info(ctx); i.Orders != 0 || i.Connected {
		t.Fatalf("purge: %+v", i)
	}
}

func TestNotifyIsRateLimited(t *testing.T) {
	ctx := context.Background()
	f := newFake(t, "good-key-123")
	s := newSvc(t, f, now)
	_ = s.Connect(ctx, "good-key-123", false)
	var limited bool
	for i := 0; i < 40; i++ {
		if err := s.Notify(ctx, fmt.Sprintf("X%d", i)); err != nil && err != ErrNotFound {
			limited = true
		}
	}
	if !limited {
		t.Fatal("the public notification endpoint must be rate limited")
	}
}

func TestSummarizeBoundariesAndClassification(t *testing.T) {
	// 23:30 UTC on the 10th is 06:30 WIB on the 11th: belongs to the 11th.
	late := time.Date(2026, 3, 10, 23, 30, 0, 0, time.UTC).Unix()
	rows := []Row{{OrderID: "x", Amount: 10, Status: "settlement", PaymentType: "qris", CreatedAt: late}, {OrderID: "y", Amount: 5, Status: "capture", Fraud: "challenge", PaymentType: "credit_card", CreatedAt: late}}
	s := Summarize(rows, now, 3)
	if s.Today != 10 || s.Series[2].Revenue != 10 {
		t.Fatalf("WIB day boundary: %+v", s)
	}
	for in, want := range map[string]string{"bank_transfer": "va", "echannel": "va", "qris": "qris", "gopay": "ewallet", "shopeepay": "ewallet", "credit_card": "card", "cstore": "other", "x": "other"} {
		if Category(in) != want {
			t.Fatalf("%s -> %s", in, Category(in))
		}
	}
	for in, want := range map[string]string{"settlement": "success", "capture": "success", "pending": "pending", "expire": "expired", "deny": "failed", "cancel": "failed", "refund": "refunded", "weird": "other"} {
		if Outcome(in) != want {
			t.Fatalf("%s -> %s", in, Outcome(in))
		}
	}
	if e := Summarize(nil, now, 7); e.ByMethod == nil || e.Recent == nil {
		t.Fatal("empty lists must serialise as [] not null")
	}
	if Summarize(nil, now, 0).Days != 1 || Summarize(nil, now, 7).SuccessRate != 0 {
		t.Fatal("empty input")
	}
}
