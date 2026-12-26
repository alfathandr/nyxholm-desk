package server

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"time"
)

// fakeUnitsFX is a fake FX cache: only the listed currencies have a rate.
type fakeUnitsFX struct{ rates map[string]float64 }

func (f fakeUnitsFX) Convert(float64, string) (float64, float64, time.Time, error) {
	return 0, 0, time.Time{}, errors.New("not used")
}

func (f fakeUnitsFX) UnitsPerUSD(cur string) (float64, error) {
	if v, ok := f.rates[cur]; ok {
		return v, nil
	}
	return 0, errors.New("no rate")
}

func TestInternalCredentialsCarryAccountUnitsPerUsd(t *testing.T) {
	h := newHarness(t)
	h.feat.TradingFX = fakeUnitsFX{rates: map[string]float64{"EUR": 0.925123456789, "JPY": 150.5, "EUC": 92.5}}
	px := h.wired.TradingEgressProxy
	h.engineToken("tok-fx")

	cases := []struct {
		currency string
		want     string
	}{
		{"EUR", "0.925123"},
		{"jpy", "150.5"},
		{"EUC", "92.5"},
		{"USD", ""}, // the engine knows USD itself
		{"USC", ""}, // and USC
		{"VND", ""}, // no rate in the cache: never a guess
		{"", ""},    // currency not known yet
	}
	for i, c := range cases {
		in := exnessInput("Akun " + c.currency)
		in.Currency = c.currency
		in.AccountID = "1234567" + strconv.Itoa(i)
		a, err := h.feat.ExnessAcct.Create(h.own(), in)
		if err != nil {
			t.Fatal(err)
		}
		req := httptest.NewRequest(http.MethodGet, "/internal/trading/accounts/"+a.ID+"/credentials", nil)
		req.Header.Set("Proxy-Authorization", "Bearer tok-fx")
		rr := httptest.NewRecorder()
		px.ServeHTTP(rr, req)
		if rr.Code != http.StatusOK {
			t.Fatalf("%s: %d %s", c.currency, rr.Code, rr.Body)
		}
		var got map[string]string
		_ = json.Unmarshal(rr.Body.Bytes(), &got)
		if got["accountUnitsPerUsd"] != c.want {
			t.Fatalf("%q: accountUnitsPerUsd=%q want %q", c.currency, got["accountUnitsPerUsd"], c.want)
		}
		if c.want == "" && strings.Contains(rr.Body.String(), "accountUnitsPerUsd") {
			t.Fatalf("%q: empty rate must be omitted: %s", c.currency, rr.Body)
		}
		if got["currency"] != strings.ToUpper(c.currency) && c.currency != "" {
			t.Fatalf("%q: currency=%q", c.currency, got["currency"])
		}
	}
}

func TestInternalCredentialsWithoutFXService(t *testing.T) {
	h := newHarness(t)
	h.feat.TradingFX = nil
	px := h.wired.TradingEgressProxy
	h.engineToken("tok-fx")
	in := exnessInput("Tanpa FX")
	in.Currency = "EUR"
	a, err := h.feat.ExnessAcct.Create(h.own(), in)
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest(http.MethodGet, "/internal/trading/accounts/"+a.ID+"/credentials", nil)
	req.Header.Set("Proxy-Authorization", "Bearer tok-fx")
	rr := httptest.NewRecorder()
	px.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK || strings.Contains(rr.Body.String(), "accountUnitsPerUsd") {
		t.Fatalf("%d %s", rr.Code, rr.Body)
	}
}

// Testing the connection of the active account teaches the registry its currency; the engine must then
// re-fetch the credentials so it gets the matching rate.
func TestTestActiveAccountReactivatesEngineWhenCurrencyLearned(t *testing.T) {
	h := newHarness(t)
	access := h.onboard()
	hdr := bearer(access)
	fe := &fakeEngine{}
	h.feat.Trading = newFakeEngine(t, fe)

	r := h.do("POST", "/v1/trading/accounts", map[string]any{"alias": "Utama", "accountId": "123456784821", "apiKey": "KEY-FX-1", "apiSecret": "SEC-FX-1", "mode": "real"}, hdr)
	if r.status != http.StatusCreated {
		t.Fatalf("create %d %s", r.status, r.body)
	}
	id := r.json(t)["id"].(string)
	if r := h.do("POST", "/v1/trading/accounts/"+id+"/activate", nil, hdr); r.status != 200 {
		t.Fatalf("activate %d %s", r.status, r.body)
	}
	if len(fe.active) != 1 {
		t.Fatalf("activations before test: %v", fe.active)
	}
	if r := h.do("POST", "/v1/trading/accounts/"+id+"/test", nil, hdr); r.status != 200 {
		t.Fatalf("test %d %s", r.status, r.body)
	}
	if len(fe.active) != 2 || fe.active[1] != id {
		t.Fatalf("engine not refreshed after currency learned: %v", fe.active)
	}
	// Currency unchanged on a second test: no extra activation.
	if r := h.do("POST", "/v1/trading/accounts/"+id+"/test", nil, hdr); r.status != 200 {
		t.Fatalf("test2 %d %s", r.status, r.body)
	}
	if len(fe.active) != 2 {
		t.Fatalf("unexpected extra activation: %v", fe.active)
	}
}
