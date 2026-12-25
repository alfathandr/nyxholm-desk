package fxrate

import (
	"context"
	"database/sql"
	"errors"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	_ "modernc.org/sqlite"
)

type fakeBroker struct {
	v   float64
	err error
}

func (f fakeBroker) Quote(context.Context, string) (float64, error) { return f.v, f.err }

func newSvc(t *testing.T, fr, er string) *Service {
	t.Helper()
	s := New(nil, http.DefaultClient, nil, 20*time.Minute)
	s.frankfurterBase, s.erBase = fr, er
	return s
}

func srv(status int, body string) *httptest.Server {
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(status)
		_, _ = w.Write([]byte(body))
	}))
}

const frV2 = `[{"date":"2026-12-12","base":"USD","quote":"IDR","rate":16350},{"date":"2026-12-12","base":"USD","quote":"EUR","rate":0.85},{"date":"2026-12-12","base":"USD","quote":"GBP","rate":0.75},{"date":"2026-12-12","base":"USD","quote":"AUD","rate":1.5}]`
const frV1 = `{"base":"USD","rates":{"IDR":16000,"EUR":0.8}}`
const erBody = `{"result":"success","rates":{"IDR":16400,"EUR":0.86,"GBP":0.76,"AUD":1.51,"JPY":150}}`

func TestFrankfurterV2AndCross(t *testing.T) {
	fr := srv(200, frV2)
	defer fr.Close()
	s := newSvc(t, fr.URL, "http://127.0.0.1:1")
	if err := s.Refresh(context.Background()); err != nil {
		t.Fatal(err)
	}
	snap, _ := s.Snapshot()
	if snap.Source != SourceFrankfurter || snap.USDIDR != 16350 {
		t.Fatalf("snap %+v", snap)
	}
	if math.Abs(snap.Rates["EURIDR"]-16350/0.85) > 1e-6 {
		t.Fatalf("cross %v", snap.Rates)
	}
}

func TestFrankfurterV1Shape(t *testing.T) {
	m, err := ParseRates([]byte(frV1))
	if err != nil || m["IDR"] != 16000 {
		t.Fatal(m, err)
	}
	m, err = ParseRates([]byte(`{"rates":[{"quote":"IDR","rate":"16100"}]}`))
	if err != nil || m["IDR"] != 16100 {
		t.Fatal(m, err)
	}
	if _, err := ParseRates([]byte(`{"result":"error"}`)); err == nil {
		t.Fatal("want error")
	}
}

func TestFallbackToERAPI(t *testing.T) {
	fr := srv(500, "boom")
	er := srv(200, erBody)
	defer fr.Close()
	defer er.Close()
	s := newSvc(t, fr.URL, er.URL)
	if err := s.Refresh(context.Background()); err != nil {
		t.Fatal(err)
	}
	snap, _ := s.Snapshot()
	if snap.Source != SourceERAPI || snap.USDIDR != 16400 {
		t.Fatalf("%+v", snap)
	}
	if r := snap.Rates["JPYIDR"]; math.Abs(r-16400.0/150) > 1e-6 {
		t.Fatalf("JPY cross rate missing or wrong: %v", r)
	}
	if _, ok := snap.Rates["VNDIDR"]; ok {
		t.Fatal("unexpected currency")
	}
}

func TestConvertJPYAndMoreCents(t *testing.T) {
	fr := srv(500, "boom")
	er := srv(200, erBody)
	defer fr.Close()
	defer er.Close()
	s := newSvc(t, fr.URL, er.URL)
	_ = s.Refresh(context.Background())
	idr, rate, _, err := s.Convert(15000, "JPY")
	if err != nil || math.Abs(rate-16400.0/150) > 1e-6 || math.Abs(idr-15000*16400.0/150) > 1e-6 {
		t.Fatal(idr, rate, err)
	}
	idr, _, _, err = s.Convert(1500000, "JPC")
	if err != nil || math.Abs(idr-15000*16400.0/150) > 1e-6 {
		t.Fatal("JPC is 1/100 of JPY", idr, err)
	}
	if idr, _, _, err = s.Convert(25000, "IDC"); err != nil || idr != 250 {
		t.Fatal("IDC is 1/100 of IDR", idr, err)
	}
	if _, _, _, err = s.Convert(1, "VND"); err == nil {
		t.Fatal("unsupported currency must report no rate")
	}
}

func TestPartialFrankfurterFilledByERAPI(t *testing.T) {
	fr := srv(200, frV1)
	er := srv(200, erBody)
	defer fr.Close()
	defer er.Close()
	s := newSvc(t, fr.URL, er.URL)
	if err := s.Refresh(context.Background()); err != nil {
		t.Fatal(err)
	}
	snap, _ := s.Snapshot()
	if snap.USDIDR != 16000 || snap.Rates["GBPIDR"] == 0 {
		t.Fatalf("%+v", snap)
	}
}

func TestBrokerPriorityAndNotAvailable(t *testing.T) {
	fr := srv(200, frV2)
	defer fr.Close()
	s := newSvc(t, fr.URL, "http://127.0.0.1:1")
	s.SetBroker(fakeBroker{v: 16500})
	_ = s.Refresh(context.Background())
	snap, _ := s.Snapshot()
	if snap.Source != SourceBroker || snap.USDIDR != 16500 {
		t.Fatalf("%+v", snap)
	}
	s2 := newSvc(t, fr.URL, "http://127.0.0.1:1")
	s2.SetBroker(fakeBroker{err: ErrNotAvailable})
	_ = s2.Refresh(context.Background())
	snap, _ = s2.Snapshot()
	if snap.Source != SourceFrankfurter {
		t.Fatalf("%+v", snap)
	}
}

func TestConvertCents(t *testing.T) {
	fr := srv(200, frV2)
	defer fr.Close()
	s := newSvc(t, fr.URL, "http://127.0.0.1:1")
	if _, _, _, err := s.Convert(1, "USD"); !errors.Is(err, ErrNoRate) {
		t.Fatal(err)
	}
	_ = s.Refresh(context.Background())
	idr, rate, _, err := s.Convert(10000, "USC")
	if err != nil || rate != 16350 || math.Abs(idr-1635000) > 1e-6 {
		t.Fatal(idr, rate, err)
	}
	idr, _, _, _ = s.Convert(2, "USD")
	if idr != 32700 {
		t.Fatal(idr)
	}
	idr, _, _, _ = s.Convert(100, "EUC")
	if math.Abs(idr-16350/0.85) > 1e-6 {
		t.Fatal(idr)
	}
	idr, rate, _, _ = s.Convert(500, "IDR")
	if idr != 500 || rate != 1 {
		t.Fatal(idr)
	}
	if _, _, _, err := s.Convert(1, "XYZ"); err == nil {
		t.Fatal("want err")
	}
}

func TestStaleKeepsCache(t *testing.T) {
	ok := true
	h := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !ok {
			w.WriteHeader(500)
			return
		}
		_, _ = w.Write([]byte(frV2))
	}))
	defer h.Close()
	s := newSvc(t, h.URL, h.URL)
	_ = s.Refresh(context.Background())
	if snap, _ := s.Snapshot(); snap.Stale {
		t.Fatal("fresh should not be stale")
	}
	ok = false
	if err := s.Refresh(context.Background()); err == nil {
		t.Fatal("want error")
	}
	snap, has := s.Snapshot()
	if !has || !snap.Stale || snap.USDIDR != 16350 {
		t.Fatalf("%+v", snap)
	}
}

func TestPersistAndLoad(t *testing.T) {
	db, err := sql.Open("sqlite", "file:fxtest?mode=memory&cache=shared")
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	if _, err := db.Exec(`CREATE TABLE fx_rates (base TEXT NOT NULL, quote TEXT NOT NULL, rate REAL NOT NULL, source TEXT NOT NULL, updated_at INTEGER NOT NULL, PRIMARY KEY (base, quote))`); err != nil {
		t.Fatal(err)
	}
	fr := srv(200, frV2)
	defer fr.Close()
	s := newSvc(t, fr.URL, "")
	s.db = db
	if err := s.Refresh(context.Background()); err != nil {
		t.Fatal(err)
	}
	s2 := newSvc(t, "http://127.0.0.1:1", "http://127.0.0.1:1")
	s2.db = db
	s2.load(context.Background())
	snap, ok := s2.Snapshot()
	if !ok || snap.USDIDR != 16350 || snap.Source != SourceFrankfurter {
		t.Fatalf("%+v", snap)
	}
}

func TestFormatAndInterval(t *testing.T) {
	cases := map[float64]string{31350: "Rp 31.350", 0: "Rp 0", 999: "Rp 999", 1234567.6: "Rp 1.234.568", -1500: "-Rp 1.500"}
	for in, want := range cases {
		if got := FormatIDR(in); got != want {
			t.Errorf("%v: %q want %q", in, got, want)
		}
	}
	if ClampInterval(time.Minute) != 15*time.Minute || ClampInterval(time.Hour) != 30*time.Minute || ClampInterval(0) != 20*time.Minute {
		t.Fatal("clamp")
	}
	if got := FormatWIB(time.Date(2026, 1, 1, 7, 20, 0, 0, time.UTC)); got != "14:20 WIB" {
		t.Fatal(got)
	}
}

func TestHandler(t *testing.T) {
	fr := srv(200, frV2)
	defer fr.Close()
	s := newSvc(t, fr.URL, "")
	rec := httptest.NewRecorder()
	s.Handler().ServeHTTP(rec, httptest.NewRequest("GET", "/v1/trading/fx", nil))
	if rec.Code != 503 {
		t.Fatal(rec.Code)
	}
	_ = s.Refresh(context.Background())
	rec = httptest.NewRecorder()
	s.Handler().ServeHTTP(rec, httptest.NewRequest("GET", "/v1/trading/fx", nil))
	if rec.Code != 200 || !strings.Contains(rec.Body.String(), `"usdIdr":16350`) || !strings.Contains(rec.Body.String(), `WIB`) {
		t.Fatal(rec.Code, rec.Body.String())
	}
}

func TestUnitsPerUSD(t *testing.T) {
	fr := srv(200, frV2)
	defer fr.Close()
	s := newSvc(t, fr.URL, "http://127.0.0.1:1")
	if _, err := s.UnitsPerUSD("EUR"); !errors.Is(err, ErrNoRate) {
		t.Fatalf("before any rate: %v", err)
	}
	if err := s.Refresh(context.Background()); err != nil {
		t.Fatal(err)
	}
	want := map[string]float64{"USD": 1, "USC": 100, "EUR": 0.85, "EUC": 85, "IDR": 16350, " eur ": 0.85}
	for cur, w := range want {
		got, err := s.UnitsPerUSD(cur)
		if err != nil || math.Abs(got-w) > 1e-9 {
			t.Fatalf("%q: got %v err %v want %v", cur, got, err, w)
		}
	}
	// No rate in the cache (JPY absent from the fixture), unknown or empty currency: never a guess.
	for _, cur := range []string{"JPY", "VND", "XYZ", ""} {
		if v, err := s.UnitsPerUSD(cur); !errors.Is(err, ErrNoRate) || v != 0 {
			t.Fatalf("%q: want ErrNoRate, got %v %v", cur, v, err)
		}
	}
	// A rate older than MaxUnitsAge is refused.
	s.now = func() time.Time { return time.Now().Add(MaxUnitsAge + time.Hour) }
	if _, err := s.UnitsPerUSD("EUR"); !errors.Is(err, ErrNoRate) {
		t.Fatalf("stale: %v", err)
	}
	// USD itself needs no rate.
	if v, err := s.UnitsPerUSD("USD"); err != nil || v != 1 {
		t.Fatalf("USD: %v %v", v, err)
	}
}
