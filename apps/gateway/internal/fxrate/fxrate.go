// Package fxrate keeps a USD-based FX rate cache (memory + SQLite) so the UI can show IDR equivalents of trading
// account amounts. Sources in priority order: broker quote (optional provider), frankfurter.dev, open.er-api.com.
package fxrate

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

// AllowedEgressHosts are the outbound hosts this package contacts (feed to egress.NewPolicy).
var AllowedEgressHosts = []string{"api.frankfurter.dev", "open.er-api.com"}

const (
	frankfurterURL = "https://api.frankfurter.dev"
	erAPIURL       = "https://open.er-api.com"
	maxBody        = 1 << 20

	// Source labels.
	SourceBroker      = "broker"
	SourceFrankfurter = "frankfurter"
	SourceERAPI       = "open.er-api"
)

// Quotes are the currencies fetched against USD. IDR is mandatory; the others serve cross rates.
var Quotes = []string{
	"IDR", "EUR", "GBP", "AUD", "JPY", "CHF", "CAD", "SGD", "NZD", "CNY", "HKD", "MYR", "THB", "KRW", "INR", "PHP", "ZAR",
}

// centBase maps Exness cent currencies to the currency they are one hundredth of.
var centBase = map[string]string{
	"USC": "USD", "EUC": "EUR", "GBC": "GBP", "CHC": "CHF", "AUC": "AUD",
	"CAC": "CAD", "IDC": "IDR", "VNC": "VND", "JPC": "JPY", "THC": "THB",
}

// ErrNotAvailable is returned by a QuoteProvider that cannot supply the symbol.
var ErrNotAvailable = errors.New("fxrate: quote not available")

// ErrNoRate is returned when no rate is known yet for a currency.
var ErrNoRate = errors.New("fxrate: no rate available")

// QuoteProvider supplies a live broker quote (mid price) for a symbol such as "USDIDR".
type QuoteProvider interface {
	Quote(ctx context.Context, symbol string) (float64, error)
}

// Snapshot is a point-in-time copy of the cache.
type Snapshot struct {
	Rates     map[string]float64 // "IDR" = USD->IDR, "EURIDR" = EUR->IDR, ...
	USDIDR    float64
	Source    string
	UpdatedAt time.Time
	Stale     bool
}

// Service caches rates and refreshes them in the background.
type Service struct {
	db       *sql.DB
	http     *http.Client
	log      *slog.Logger
	broker   QuoteProvider
	interval time.Duration
	now      func() time.Time

	frankfurterBase string
	erBase          string

	mu      sync.RWMutex
	usd     map[string]float64 // USD -> quote
	source  string
	updated time.Time
	failing bool
}

// New builds a Service. db may be nil (memory only). interval is clamped to 15..30 minutes.
func New(db *sql.DB, c *http.Client, log *slog.Logger, interval time.Duration) *Service {
	if c == nil {
		c = &http.Client{Timeout: 10 * time.Second}
	}
	if log == nil {
		log = slog.Default()
	}
	return &Service{
		db: db, http: c, log: log, interval: ClampInterval(interval), now: time.Now,
		frankfurterBase: frankfurterURL, erBase: erAPIURL, usd: map[string]float64{},
	}
}

// SetBroker plugs an optional broker quote provider (USDIDR).
func (s *Service) SetBroker(p QuoteProvider) { s.broker = p }

// ClampInterval limits the refresh interval to 15..30 minutes (0 means 20).
func ClampInterval(d time.Duration) time.Duration {
	if d <= 0 {
		return 20 * time.Minute
	}
	if d < 15*time.Minute {
		return 15 * time.Minute
	}
	if d > 30*time.Minute {
		return 30 * time.Minute
	}
	return d
}

// IntervalFromEnv reads NYX_FX_REFRESH_MINUTES (clamped to 15..30, default 20).
func IntervalFromEnv() time.Duration {
	n, err := strconv.Atoi(strings.TrimSpace(os.Getenv("NYX_FX_REFRESH_MINUTES")))
	if err != nil {
		return ClampInterval(0)
	}
	return ClampInterval(time.Duration(n) * time.Minute)
}

// Run loads the persisted cache, refreshes once, then refreshes every interval until ctx is cancelled.
func (s *Service) Run(ctx context.Context) {
	s.load(ctx)
	s.Refresh(ctx)
	t := time.NewTicker(s.interval)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			s.Refresh(ctx)
		}
	}
}

// Refresh fetches fresh rates. On total failure the cached values are kept and flagged stale.
func (s *Service) Refresh(ctx context.Context) error {
	usd := map[string]float64{}
	source := ""

	if fiat, src, err := s.fetchFiat(ctx); err == nil {
		for k, v := range fiat {
			usd[k] = v
		}
		source = src
	} else {
		s.log.Warn("fxrate: fiat sources failed", "err", err)
	}
	if s.broker != nil {
		if v, err := s.broker.Quote(ctx, "USDIDR"); err == nil && v > 0 {
			usd["IDR"] = v
			source = SourceBroker
		} else if err != nil && !errors.Is(err, ErrNotAvailable) {
			s.log.Warn("fxrate: broker quote failed", "err", err)
		}
	}
	if usd["IDR"] <= 0 {
		s.mu.Lock()
		s.failing = true
		s.mu.Unlock()
		return fmt.Errorf("fxrate: all sources failed")
	}

	now := s.now()
	s.mu.Lock()
	// Keep previously known crosses if this round only produced IDR (e.g. broker alone).
	for k, v := range s.usd {
		if _, ok := usd[k]; !ok {
			usd[k] = v
		}
	}
	s.usd, s.source, s.updated, s.failing = usd, source, now, false
	s.mu.Unlock()
	s.persist(ctx, usd, source, now)
	return nil
}

func (s *Service) fetchFiat(ctx context.Context) (map[string]float64, string, error) {
	var errs []string
	var best map[string]float64
	bestSrc := ""
	for _, src := range []struct {
		name string
		fn   func(context.Context) (map[string]float64, error)
	}{
		{SourceFrankfurter, s.fetchFrankfurter},
		{SourceERAPI, s.fetchERAPI},
	} {
		m, err := src.fn(ctx)
		if err != nil {
			errs = append(errs, src.name+": "+err.Error())
			continue
		}
		if best == nil {
			best, bestSrc = m, src.name
		} else {
			for k, v := range m { // fill gaps only
				if _, ok := best[k]; !ok {
					best[k] = v
				}
			}
		}
		if complete(best) {
			break
		}
	}
	if best == nil {
		return nil, "", errors.New(strings.Join(errs, "; "))
	}
	return best, bestSrc, nil
}

func complete(m map[string]float64) bool {
	for _, q := range Quotes {
		if m[q] <= 0 {
			return false
		}
	}
	return true
}

func (s *Service) get(ctx context.Context, url string) ([]byte, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Accept", "application/json")
	resp, err := s.http.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("status %d", resp.StatusCode)
	}
	return io.ReadAll(io.LimitReader(resp.Body, maxBody))
}

func (s *Service) fetchFrankfurter(ctx context.Context) (map[string]float64, error) {
	body, err := s.get(ctx, s.frankfurterBase+"/v2/rates?base=USD&quotes="+strings.Join(Quotes, ","))
	if err != nil {
		return nil, err
	}
	return ParseRates(body)
}

func (s *Service) fetchERAPI(ctx context.Context) (map[string]float64, error) {
	body, err := s.get(ctx, s.erBase+"/v6/latest/USD")
	if err != nil {
		return nil, err
	}
	m, err := ParseRates(body)
	if err != nil {
		return nil, err
	}
	out := map[string]float64{}
	for _, q := range Quotes {
		if v := m[q]; v > 0 {
			out[q] = v
		}
	}
	return out, nil
}

func num(v any) float64 {
	switch t := v.(type) {
	case float64:
		return t
	case string:
		f, _ := strconv.ParseFloat(t, 64)
		return f
	}
	return 0
}

// ParseRates extracts quote->rate from the response shapes of frankfurter v1 ({"rates":{"IDR":x}}), v2 (array of
// {"quote","rate"} or an object wrapping it) and open.er-api.com ({"result":"success","rates":{...}}).
func ParseRates(body []byte) (map[string]float64, error) {
	var root any
	if err := json.Unmarshal(body, &root); err != nil {
		return nil, fmt.Errorf("invalid json: %w", err)
	}
	out := map[string]float64{}
	var walk func(v any)
	walk = func(v any) {
		switch t := v.(type) {
		case []any:
			for _, it := range t {
				walk(it)
			}
		case map[string]any:
			if r, ok := t["result"].(string); ok && r != "success" {
				return
			}
			if q, ok := t["quote"].(string); ok {
				if r := num(t["rate"]); r > 0 {
					out[strings.ToUpper(q)] = r
				}
			}
			switch rt := t["rates"].(type) {
			case map[string]any:
				for k, rv := range rt {
					if r := num(rv); r > 0 {
						out[strings.ToUpper(k)] = r
					}
				}
			case []any:
				walk(rt)
			}
			if d, ok := t["data"]; ok {
				walk(d)
			}
		}
	}
	walk(root)
	if out["IDR"] <= 0 {
		return nil, errors.New("IDR rate missing")
	}
	return out, nil
}

func (s *Service) load(ctx context.Context) {
	if s.db == nil {
		return
	}
	rows, err := s.db.QueryContext(ctx, `SELECT quote, rate, source, updated_at FROM fx_rates WHERE base='USD'`)
	if err != nil {
		s.log.Warn("fxrate: load cache", "err", err)
		return
	}
	defer rows.Close()
	usd := map[string]float64{}
	var src string
	var upd int64
	for rows.Next() {
		var q, sc string
		var r float64
		var u int64
		if err := rows.Scan(&q, &r, &sc, &u); err != nil {
			return
		}
		usd[q] = r
		if q == "IDR" {
			src = sc
		}
		if u > upd {
			upd = u
		}
	}
	if usd["IDR"] <= 0 {
		return
	}
	s.mu.Lock()
	if s.updated.IsZero() {
		s.usd, s.source, s.updated = usd, src, time.Unix(upd, 0)
	}
	s.mu.Unlock()
}

func (s *Service) persist(ctx context.Context, usd map[string]float64, source string, at time.Time) {
	if s.db == nil {
		return
	}
	for q, r := range usd {
		src := source
		if q != "IDR" && source == SourceBroker {
			src = SourceFrankfurter
		}
		_, err := s.db.ExecContext(ctx, `INSERT INTO fx_rates(base, quote, rate, source, updated_at) VALUES('USD', $1, $2, $3, $4)
ON CONFLICT(base, quote) DO UPDATE SET rate=excluded.rate, source=excluded.source, updated_at=excluded.updated_at`,
			q, r, src, at.Unix())
		if err != nil {
			s.log.Warn("fxrate: persist", "err", err)
			return
		}
	}
}

// Snapshot returns the current cache state; ok is false before any rate is known.
func (s *Service) Snapshot() (Snapshot, bool) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	idr := s.usd["IDR"]
	if idr <= 0 {
		return Snapshot{}, false
	}
	rates := map[string]float64{"IDR": idr}
	for _, q := range Quotes {
		if q == "IDR" {
			continue
		}
		if r := s.usd[q]; r > 0 {
			rates[q+"IDR"] = idr / r
		}
	}
	stale := s.failing || s.now().Sub(s.updated) > 2*s.interval
	return Snapshot{Rates: rates, USDIDR: idr, Source: s.source, UpdatedAt: s.updated, Stale: stale}, true
}

// Convert converts amount in the given account currency (any of Quotes, USD, or a cent currency such as USC/EUC/JPC)
// to IDR. Cent currencies are 1/100 of their base currency.
func (s *Service) Convert(amount float64, currency string) (idr, rate float64, updatedAt time.Time, err error) {
	snap, ok := s.Snapshot()
	if !ok {
		return 0, 0, time.Time{}, ErrNoRate
	}
	cur := strings.ToUpper(strings.TrimSpace(currency))
	div := 1.0
	if base, ok := centBase[cur]; ok {
		cur, div = base, 100
	}
	switch cur {
	case "IDR":
		return amount / div, 1, snap.UpdatedAt, nil
	case "USD":
		rate = snap.USDIDR
	default:
		r, ok := snap.Rates[cur+"IDR"]
		if !ok {
			return 0, 0, time.Time{}, fmt.Errorf("%w: %s", ErrNoRate, cur)
		}
		rate = r
	}
	return amount / div * rate, rate, snap.UpdatedAt, nil
}

// MaxUnitsAge is the oldest cached rate UnitsPerUSD still trusts for sizing risk. Older data is refused instead of guessed.
const MaxUnitsAge = 24 * time.Hour

// UnitsPerUSD returns how many units of the account currency equal one USD (USD is 1, EUR about 0.92, JPY about 150,
// cent currencies are 100 times their base such as USC 100). It returns ErrNoRate when the currency is unknown, no
// rate is cached, or the cached rate is older than MaxUnitsAge; callers must then leave the value empty.
func (s *Service) UnitsPerUSD(currency string) (float64, error) {
	cur := strings.ToUpper(strings.TrimSpace(currency))
	if cur == "" {
		return 0, fmt.Errorf("%w: empty currency", ErrNoRate)
	}
	mult := 1.0
	if base, ok := centBase[cur]; ok {
		cur, mult = base, 100
	}
	if cur == "USD" {
		return mult, nil
	}
	s.mu.RLock()
	r, updated := s.usd[cur], s.updated
	s.mu.RUnlock()
	if r <= 0 || math.IsNaN(r) || math.IsInf(r, 0) {
		return 0, fmt.Errorf("%w: %s", ErrNoRate, cur)
	}
	if updated.IsZero() || s.now().Sub(updated) > MaxUnitsAge {
		return 0, fmt.Errorf("%w: %s (kurs kedaluwarsa)", ErrNoRate, cur)
	}
	return r * mult, nil
}

var wib = time.FixedZone("WIB", 7*3600)

// FormatWIB renders t as "HH:mm WIB".
func FormatWIB(t time.Time) string { return t.In(wib).Format("15:04") + " WIB" }

// FormatIDR renders v as Indonesian rupiah with dot grouping, e.g. "Rp 31.350" (negative: "-Rp 31.350").
func FormatIDR(v float64) string {
	r := math.Round(v)
	neg := r < 0
	if neg {
		r = -r
	}
	digits := strconv.FormatFloat(r, 'f', 0, 64)
	var parts []string
	for len(digits) > 3 {
		parts = append([]string{digits[len(digits)-3:]}, parts...)
		digits = digits[:len(digits)-3]
	}
	parts = append([]string{digits}, parts...)
	out := "Rp " + strings.Join(parts, ".")
	if neg && r != 0 {
		out = "-" + out
	}
	return out
}

// Response is the GET /v1/trading/fx payload.
type Response struct {
	Base         string             `json:"base"`
	Rates        map[string]float64 `json:"rates"`
	USDIDR       float64            `json:"usdIdr"`
	Source       string             `json:"source"`
	UpdatedAt    string             `json:"updatedAt"`
	UpdatedAtWib string             `json:"updatedAtWib"`
	Stale        bool               `json:"stale"`
}

// Handler serves GET /v1/trading/fx.
func (s *Service) Handler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			w.Header().Set("Allow", http.MethodGet)
			problem.Write(w, r, http.StatusMethodNotAllowed, "method_not_allowed", "Method Not Allowed")
			return
		}
		snap, ok := s.Snapshot()
		if !ok {
			w.Header().Set("Cache-Control", "no-store")
			problem.Write(w, r, http.StatusServiceUnavailable, "fx_unavailable", "Kurs belum tersedia")
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "private, max-age=60")
		_ = json.NewEncoder(w).Encode(Response{
			Base: "USD", Rates: snap.Rates, USDIDR: snap.USDIDR, Source: snap.Source,
			UpdatedAt: snap.UpdatedAt.UTC().Format(time.RFC3339), UpdatedAtWib: FormatWIB(snap.UpdatedAt), Stale: snap.Stale,
		})
	})
}
