package fxrate

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// engineFake is a fake trading engine reached through a real HTTP round trip.
type engineFake struct {
	status int
	body   string
	hits   atomic.Int32
	paths  []string
}

type httpForwarder struct {
	base string
	c    *http.Client
}

// ForwardJSON mimics tradingx.Service.ForwardJSON: status >= 400 returns an error plus the status.
func (h httpForwarder) ForwardJSON(ctx context.Context, method, pq string, _ any, _ string, out any) (int, error) {
	req, _ := http.NewRequestWithContext(ctx, method, h.base+pq, nil)
	resp, err := h.c.Do(req)
	if err != nil {
		return 0, err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		return resp.StatusCode, errors.New("upstream " + resp.Status)
	}
	return resp.StatusCode, jsonDecode(resp.Body, out)
}

func newEngine(t *testing.T, status int, body string) (*engineFake, *EngineQuoteProvider) {
	t.Helper()
	f := &engineFake{status: status, body: body}
	srvr := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.hits.Add(1)
		f.paths = append(f.paths, r.Method+" "+r.URL.RequestURI())
		w.WriteHeader(f.status)
		_, _ = w.Write([]byte(f.body))
	}))
	t.Cleanup(srvr.Close)
	p := NewEngineQuoteProvider(httpForwarder{base: srvr.URL, c: srvr.Client()})
	p.Now = func() time.Time { return time.Date(2026, 12, 13, 10, 0, 0, 0, time.UTC) }
	return f, p
}

func TestEngineQuoteSuccessMidAndReadOnly(t *testing.T) {
	f, p := newEngine(t, 200, `{"symbol":"USDIDR","bid":"16490.5","ask":16509.5,"time":"2026-12-13T09:59:30Z"}`)
	v, err := p.Quote(context.Background(), "usdidr")
	if err != nil || v != 16500 {
		t.Fatalf("v=%v err=%v", v, err)
	}
	if len(f.paths) != 1 || f.paths[0] != "GET /v1/trading/quote?symbol=USDIDR" {
		t.Fatalf("must be a single read-only GET: %v", f.paths)
	}
}

func TestEngineQuoteRejections(t *testing.T) {
	cases := map[string]struct {
		status int
		body   string
		want   error
		any    bool
	}{
		"404 means not available": {404, `{"code":"not_found"}`, ErrNotAvailable, false},
		"405 means not available": {405, ``, ErrNotAvailable, false},
		"501 means not available": {501, ``, ErrNotAvailable, false},
		"stale tick":              {200, `{"symbol":"USDIDR","bid":16490,"ask":16510,"time":"2026-12-13T09:50:00Z"}`, ErrStaleQuote, false},
		"stale unix seconds":      {200, `{"bid":16490,"ask":16510,"time":1796000000}`, ErrStaleQuote, false},
		"500 is an error":         {500, `{}`, nil, true},
		"symbol mismatch":         {200, `{"symbol":"EURUSD","bid":1.1,"ask":1.2}`, nil, true},
		"inverted spread":         {200, `{"bid":16510,"ask":16490}`, nil, true},
		"zero bid":                {200, `{"bid":0,"ask":16490}`, nil, true},
		"out of range (garbage)":  {200, `{"bid":1.0,"ask":1.1}`, nil, true},
		"malformed json":          {200, `not json`, nil, true},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			_, p := newEngine(t, tc.status, tc.body)
			v, err := p.Quote(context.Background(), "USDIDR")
			if err == nil || v != 0 {
				t.Fatalf("want error, got v=%v err=%v", v, err)
			}
			if tc.want != nil && !errors.Is(err, tc.want) {
				t.Fatalf("want %v, got %v", tc.want, err)
			}
			if tc.any && (errors.Is(err, ErrNotAvailable)) {
				t.Fatalf("must not be silent not-available: %v", err)
			}
		})
	}
}

func TestEngineQuoteNilAndEmpty(t *testing.T) {
	var p *EngineQuoteProvider
	if _, err := p.Quote(context.Background(), "USDIDR"); !errors.Is(err, ErrNotAvailable) {
		t.Fatal(err)
	}
	_, p2 := newEngine(t, 200, `{}`)
	if _, err := p2.Quote(context.Background(), " "); !errors.Is(err, ErrNotAvailable) {
		t.Fatal(err)
	}
}

func TestServiceUsesEngineBroker(t *testing.T) {
	fr := srv(200, frV2)
	defer fr.Close()
	_, p := newEngine(t, 200, `{"symbol":"USDIDR","bid":16490,"ask":16510,"time":"2026-12-13T09:59:59Z"}`)
	s := newSvc(t, fr.URL, "http://127.0.0.1:1")
	s.SetBroker(p)
	if err := s.Refresh(context.Background()); err != nil {
		t.Fatal(err)
	}
	snap, _ := s.Snapshot()
	if snap.Source != SourceBroker || snap.USDIDR != 16500 || snap.Stale {
		t.Fatalf("%+v", snap)
	}
	// Crosses still come from Frankfurter.
	if snap.Rates["EURIDR"] == 0 {
		t.Fatalf("cross missing: %v", snap.Rates)
	}
}

func TestServiceBrokerFailureFallsBack(t *testing.T) {
	for name, status := range map[string]int{"engine without endpoint": 404, "engine error": 500} {
		t.Run(name, func(t *testing.T) {
			fr := srv(200, frV2)
			defer fr.Close()
			_, p := newEngine(t, status, `{}`)
			s := newSvc(t, fr.URL, "http://127.0.0.1:1")
			s.SetBroker(p)
			if err := s.Refresh(context.Background()); err != nil {
				t.Fatal(err)
			}
			snap, _ := s.Snapshot()
			if snap.Source != SourceFrankfurter || snap.USDIDR != 16350 || snap.Stale {
				t.Fatalf("%+v", snap)
			}
		})
	}
}

func TestServiceStaleBrokerTickFallsBackThenMarksStale(t *testing.T) {
	fr := srv(200, frV2)
	defer fr.Close()
	_, p := newEngine(t, 200, `{"bid":16490,"ask":16510,"time":"2026-12-13T09:00:00Z"}`) // 1h old
	s := newSvc(t, fr.URL, "http://127.0.0.1:1")
	s.SetBroker(p)
	_ = s.Refresh(context.Background())
	if snap, _ := s.Snapshot(); snap.Source != SourceFrankfurter {
		t.Fatalf("stale tick must not win: %+v", snap)
	}

	// All sources fail afterwards: cache is kept and flagged stale.
	fr.Close()
	s.frankfurterBase, s.erBase = "http://127.0.0.1:1", "http://127.0.0.1:1"
	if err := s.Refresh(context.Background()); err == nil {
		t.Fatal("want error when every source fails")
	}
	snap, ok := s.Snapshot()
	if !ok || !snap.Stale || snap.USDIDR != 16350 {
		t.Fatalf("%+v", snap)
	}

	// Time-based staleness: no failure flag, but the snapshot is older than 2 intervals.
	fr2 := srv(200, frV2)
	defer fr2.Close()
	s.frankfurterBase = fr2.URL
	if err := s.Refresh(context.Background()); err != nil {
		t.Fatal(err)
	}
	if snap, _ := s.Snapshot(); snap.Stale {
		t.Fatal("fresh refresh must clear stale")
	}
	base := time.Now()
	s.now = func() time.Time { return base.Add(3 * s.interval) }
	if snap, _ := s.Snapshot(); !snap.Stale {
		t.Fatal("old snapshot must be stale")
	}
}

func TestEngineProviderHidesNoSecretsInError(t *testing.T) {
	_, p := newEngine(t, 500, `{"detail":"token=abc"}`)
	_, err := p.Quote(context.Background(), "USDIDR")
	if err == nil || strings.Contains(err.Error(), "abc") {
		t.Fatalf("%v", err)
	}
}

func jsonDecode(r interface{ Read([]byte) (int, error) }, out any) error {
	return json.NewDecoder(r).Decode(out)
}
