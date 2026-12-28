package server

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"math"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/engines"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/exnessacct"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

// engineTestRequest and engineTestResponse are the contract with POST /v1/trading/accounts/test-connection on the engine.
type engineTestRequest struct {
	AccountID        string `json:"accountId"`
	APIKey           string `json:"apiKey"`
	APISecret        string `json:"apiSecret"`
	DiscoveryBaseURL string `json:"discoveryBaseUrl"`
	AccountTypeHint  string `json:"accountTypeHint"`
}

type engineTestResponse struct {
	OK                  bool              `json:"ok"`
	Message             string            `json:"message"`
	Currency            string            `json:"currency"`
	Leverage            float64           `json:"leverage"`
	Balance             json.RawMessage   `json:"balance"`
	Equity              json.RawMessage   `json:"equity"`
	DetectedAccountType string            `json:"detectedAccountType"`
	Symbols             []json.RawMessage `json:"symbols"`
	Specs               []json.RawMessage `json:"specs"`
}

func (f *Features) exnessProblem(w http.ResponseWriter, r *http.Request, err error) {
	var up *tradingx.UpstreamProblem
	switch {
	case errors.Is(err, exnessacct.ErrNotFound):
		problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Account not found")
	case errors.Is(err, exnessacct.ErrTaken):
		problem.Write(w, r, http.StatusConflict, "account_taken", "Nomor akun Exness ini sudah terdaftar.")
	case errors.Is(err, engines.ErrNoMemory):
		problem.Write(w, r, http.StatusServiceUnavailable, "engine_no_memory", noMemory)
	case errors.Is(err, engines.ErrNotReady), errors.Is(err, engines.ErrNone):
		problem.Write(w, r, http.StatusServiceUnavailable, "engine_starting", "Akun trading masih disiapkan. Coba lagi sebentar.")
	case errors.Is(err, exnessacct.ErrDisabled):
		problem.Write(w, r, http.StatusConflict, "account_disabled", "Account is disabled")
	case errors.Is(err, exnessacct.ErrValidation):
		msg := "Invalid account data"
		if parts := strings.SplitN(err.Error(), "\n", 2); len(parts) == 2 {
			msg = parts[1]
		}
		problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, msg)
	case errors.As(err, &up):
		msg := up.Title
		if up.Detail != "" {
			msg = up.Detail
		}
		problem.Write(w, r, http.StatusBadGateway, "trading_engine_rejected", "Trading engine rejected the request: "+msg)
	default:
		problem.Write(w, r, http.StatusBadGateway, "trading_unavailable", "Trading engine is unreachable")
	}
}

// TradingAccountsHandler serves /v1/trading/accounts[/...] (session-gated Exness account registry).
func (f *Features) TradingAccountsHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.ExnessAcct == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Account registry is not configured")
			return
		}
		ctx := httpctx.With(r.Context(), r, w)
		rest := strings.Trim(strings.TrimPrefix(r.URL.Path, "/v1/trading/accounts"), "/")
		parts := []string{}
		if rest != "" {
			parts = strings.Split(rest, "/")
		}
		switch {
		case len(parts) == 0 && r.Method == http.MethodGet:
			f.exnessList(ctx, w, r)
		case len(parts) == 0 && r.Method == http.MethodPost:
			f.exnessSave(ctx, w, r, "")
		case len(parts) == 1 && r.Method == http.MethodPut:
			f.exnessSave(ctx, w, r, parts[0])
		case len(parts) == 1 && r.Method == http.MethodDelete:
			f.exnessDelete(ctx, w, r, parts[0])
		case len(parts) == 2 && parts[1] == "activate" && r.Method == http.MethodPost:
			f.exnessActivate(ctx, w, r, parts[0])
		case len(parts) == 2 && parts[1] == "enable" && r.Method == http.MethodPost:
			f.exnessEnable(ctx, w, r, parts[0])
		case len(parts) == 2 && parts[1] == "test" && r.Method == http.MethodPost:
			f.exnessTest(ctx, w, r, parts[0])
		default:
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		}
	})
}

type accountListView struct {
	exnessacct.Account
	EngineState string `json:"engineState,omitempty"`
	RunningBots int    `json:"runningBots"`
}

func (f *Features) exnessList(ctx context.Context, w http.ResponseWriter, r *http.Request) {
	list, err := f.ExnessAcct.List(ctx)
	if err != nil {
		problem.Write(w, r, http.StatusInternalServerError, problem.CodeInternal, "Failed to list accounts")
		return
	}
	views := make([]accountListView, len(list))
	hasActive := false
	for i, a := range list {
		hasActive = hasActive || a.IsActive
		views[i] = accountListView{Account: a}
		if f.Engines != nil && a.Enabled {
			st, _ := f.Engines.AccountStatus(a.ID)
			views[i].EngineState = st.State
		}
	}
	if f.Engines != nil && f.Trading != nil {
		var wg sync.WaitGroup
		sem := make(chan struct{}, 6)
		for i := range views {
			if !views[i].Enabled || views[i].EngineState != engines.StateRunning {
				continue
			}
			wg.Add(1)
			go func(idx int, acctID string) {
				defer wg.Done()
				sem <- struct{}{}
				defer func() { <-sem }()
				actx, cancel := context.WithTimeout(owner.WithAccount(ctx, acctID), 1500*time.Millisecond)
				defer cancel()
				var ov struct {
					Items []struct {
						Enabled bool `json:"enabled"`
					} `json:"items"`
				}
				if status, err := f.Trading.ForwardJSON(actx, http.MethodGet, pythonBotsBase, nil, "", &ov); err == nil && status == http.StatusOK {
					count := 0
					for _, b := range ov.Items {
						if b.Enabled {
							count++
						}
					}
					views[idx].RunningBots = count
				}
			}(i, views[i].ID)
		}
		wg.Wait()
	}
	var env *envAccountView
	if !hasActive {
		// No registry account is active: the engine may still run the env-configured account
		// (realAccountConfigured=true). Show it read-only so the list is not empty.
		env = f.engineEnvAccount(ctx)
	}
	writeJSON(w, http.StatusOK, map[string]any{"accounts": views, "envAccount": env})
}

// envAccountView is the read-only view of an account the engine runs from its environment
// secrets (EXN_*_FILE) and not from this registry. It never carries credentials.
type envAccountView struct {
	Source           string `json:"source"`
	Alias            string `json:"alias"`
	AccountIDMasked  string `json:"accountIdMasked"`
	AccountType      string `json:"accountType,omitempty"`
	Currency         string `json:"currency,omitempty"`
	Leverage         int    `json:"leverage,omitempty"`
	Mode             string `json:"mode,omitempty"`
	ConnectionStatus string `json:"connectionStatus,omitempty"`
	ReadOnly         bool   `json:"readOnly"`
}

// engineEnvAccount asks the engine which account it runs. Only an env-configured account is
// returned (registry accounts are already in the list); any engine error yields nil so the
// registry list keeps answering 200.
func (f *Features) engineEnvAccount(ctx context.Context) *envAccountView {
	if f.Trading == nil {
		return nil
	}
	var view struct {
		Source           *string `json:"source"`
		Alias            *string `json:"alias"`
		AccountIDMasked  *string `json:"accountIdMasked"`
		AccountType      *string `json:"accountType"`
		Currency         *string `json:"currency"`
		Leverage         *int    `json:"leverage"`
		Mode             *string `json:"mode"`
		ConnectionStatus *string `json:"connectionStatus"`
	}
	status, err := f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/accounts/active", nil, "", &view)
	if err != nil || status != http.StatusOK || view.Source == nil || *view.Source != "env" {
		return nil
	}
	str := func(p *string) string {
		if p == nil {
			return ""
		}
		return strings.TrimSpace(*p)
	}
	out := &envAccountView{
		Source:           "env",
		Alias:            str(view.Alias),
		AccountIDMasked:  str(view.AccountIDMasked),
		AccountType:      str(view.AccountType),
		Currency:         str(view.Currency),
		Mode:             str(view.Mode),
		ConnectionStatus: str(view.ConnectionStatus),
		ReadOnly:         true,
	}
	if out.Alias == "" {
		out.Alias = "Akun environment"
	}
	if !strings.HasPrefix(out.AccountIDMasked, "****") {
		out.AccountIDMasked = "****" // never pass an unmasked id through
	}
	if view.Leverage != nil {
		out.Leverage = *view.Leverage
	}
	return out
}

func (f *Features) exnessSave(ctx context.Context, w http.ResponseWriter, r *http.Request, id string) {
	var in exnessacct.Input
	if err := json.NewDecoder(io.LimitReader(r.Body, 64<<10)).Decode(&in); err != nil {
		problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
		return
	}
	var a exnessacct.Account
	var err error
	action := "trading.account.update"
	reactivate := false
	if id == "" {
		action = "trading.account.create"
		a, err = f.ExnessAcct.Create(ctx, in)
	} else {
		if prev, gerr := f.ExnessAcct.Get(ctx, id); gerr == nil && prev.IsActive {
			if in.Enabled != nil && !*in.Enabled {
				// Only /enable also detaches the account from the engine.
				problem.Write(w, r, http.StatusConflict, "account_active", "The active account cannot be disabled here; use /enable")
				return
			}
			reactivate = in.APIKey != "" || in.APISecret != "" ||
				in.DiscoveryBaseURL != prev.DiscoveryBaseURL
			if reactivate && f.Trading == nil {
				problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
				return
			}
		}
		a, err = f.ExnessAcct.Update(ctx, id, in)
	}
	if err != nil {
		f.record(ctx, action, "failure", nil)
		f.exnessProblem(w, r, err)
		return
	}
	if reactivate && a.Enabled {
		// The account's engine caches its credentials: re-activate that account's engine so it picks up the new ones.
		acctCtx := ctx
		if f.Engines != nil {
			acctCtx = owner.WithAccount(ctx, id)
		}
		var out json.RawMessage
		if _, ferr := f.Trading.ForwardJSON(acctCtx, http.MethodPost, "/v1/trading/accounts/active", map[string]string{"gatewayAccountId": id}, "", &out); ferr != nil {
			if f.Engines == nil || (!errors.Is(ferr, engines.ErrNone) && !errors.Is(ferr, engines.ErrNotReady)) {
				if f.Log != nil {
					f.Log.Error("trading account re-activation failed", "id", id, "err", ferr.Error())
				}
				f.record(ctx, action, "failure", map[string]string{"id": id, "error": "reactivate_failed"})
				f.exnessProblem(w, r, ferr)
				return
			}
		}
	}
	f.record(ctx, action, "success", map[string]string{"id": a.ID, "alias": a.Alias})
	code := http.StatusOK
	if id == "" {
		code = http.StatusCreated
	}
	writeJSON(w, code, a)
}

func (f *Features) exnessDelete(ctx context.Context, w http.ResponseWriter, r *http.Request, id string) {
	if cur, gerr := f.ExnessAcct.Get(ctx, id); gerr == nil && (cur.IsActive || (f.Engines != nil && cur.Enabled)) {
		// The engine must stop using the account before it disappears from the registry.
		if f.Trading == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
			return
		}
		acctCtx := ctx
		if f.Engines != nil {
			acctCtx = owner.WithAccount(ctx, id)
		}
		var out json.RawMessage
		if _, ferr := f.Trading.ForwardJSON(acctCtx, http.MethodPost, "/v1/trading/accounts/deactivate", nil, "", &out); ferr != nil {
			if f.Engines == nil || (!errors.Is(ferr, engines.ErrNone) && !errors.Is(ferr, engines.ErrNotReady)) {
				f.record(ctx, "trading.account.delete", "failure", map[string]string{"id": id})
				f.exnessProblem(w, r, ferr)
				return
			}
		}
	}
	if f.Engines != nil && f.St != nil && f.St.DB != nil {
		if tx, err := store.BeginWrite(ctx, f.St.DB); err == nil {
			_ = f.Engines.ScheduleAccountRemoval(ctx, tx, id)
			_ = tx.Commit()
		}
	}
	if err := f.ExnessAcct.Delete(ctx, id); err != nil {
		f.record(ctx, "trading.account.delete", "failure", map[string]string{"id": id})
		f.exnessProblem(w, r, err)
		return
	}
	f.record(ctx, "trading.account.delete", "success", map[string]string{"id": id})
	w.WriteHeader(http.StatusNoContent)
}

func (f *Features) exnessActivate(ctx context.Context, w http.ResponseWriter, r *http.Request, id string) {
	if f.Trading == nil {
		problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
		return
	}
	prev, prevErr := f.ExnessAcct.Active(ctx)
	a, err := f.ExnessAcct.SetActive(ctx, id)
	if err != nil {
		f.record(ctx, "trading.account.activate", "failure", map[string]string{"id": id})
		f.exnessProblem(w, r, err)
		return
	}
	// Each Exness account has its own engine process: switch the UI pointer to id and ensure id's engine is ready,
	// leaving every other enabled account's engine and bots running untouched in the background.
	acctCtx := ctx
	if f.Engines != nil {
		acctCtx = owner.WithAccount(ctx, id)
	}
	if err := f.engineReady(acctCtx); err != nil {
		if prevErr == nil && prev.ID != id {
			_, _ = f.ExnessAcct.SetActive(ctx, prev.ID)
		} else if prevErr != nil {
			_ = f.ExnessAcct.Deactivate(ctx, id)
		}
		f.exnessProblem(w, r, err)
		return
	}
	var out json.RawMessage
	if _, err := f.Trading.ForwardJSON(acctCtx, http.MethodPost, "/v1/trading/accounts/active", map[string]string{"gatewayAccountId": id}, "", &out); err != nil {
		// Keep the registry consistent with what the engine is actually using.
		if prevErr == nil && prev.ID != id {
			_, _ = f.ExnessAcct.SetActive(ctx, prev.ID)
		} else if prevErr != nil {
			_ = f.ExnessAcct.Deactivate(ctx, id)
		}
		f.record(ctx, "trading.account.activate", "failure", map[string]string{"id": id})
		f.exnessProblem(w, r, err)
		return
	}
	f.record(ctx, "trading.account.activate", "success", map[string]string{"id": id, "alias": a.Alias})
	writeJSON(w, http.StatusOK, a)
}

// exnessEnable handles POST /v1/trading/accounts/{id}/enable with body {"enabled": bool}.
// Disabling an account stops its engine while leaving other enabled accounts running.
func (f *Features) exnessEnable(ctx context.Context, w http.ResponseWriter, r *http.Request, id string) {
	var body struct {
		Enabled *bool `json:"enabled"`
	}
	if err := json.NewDecoder(io.LimitReader(r.Body, 4<<10)).Decode(&body); err != nil || body.Enabled == nil {
		problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Body must be {\"enabled\": true|false}")
		return
	}
	action := "trading.account.enable"
	prev, prevErr := f.ExnessAcct.Get(ctx, id)
	wasActive := prevErr == nil && prev.IsActive
	wasEnabled := prevErr == nil && prev.Enabled
	if (wasActive || (f.Engines != nil && wasEnabled)) && !*body.Enabled && f.Trading == nil {
		problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
		return
	}
	a, err := f.ExnessAcct.Enable(ctx, id, *body.Enabled)
	if err != nil {
		f.record(ctx, action, "failure", map[string]string{"id": id})
		f.exnessProblem(w, r, err)
		return
	}
	if (wasActive || (f.Engines != nil && wasEnabled)) && !*body.Enabled {
		acctCtx := ctx
		if f.Engines != nil {
			acctCtx = owner.WithAccount(ctx, id)
		}
		var out json.RawMessage
		if _, ferr := f.Trading.ForwardJSON(acctCtx, http.MethodPost, "/v1/trading/accounts/deactivate", nil, "", &out); ferr != nil {
			if f.Engines == nil || (!errors.Is(ferr, engines.ErrNone) && !errors.Is(ferr, engines.ErrNotReady)) {
				// Keep the registry consistent with what the engine still uses: restore enabled + active.
				f.restoreActive(ctx, "trading.account.enable.rollback", id, true)
				f.record(ctx, action, "failure", map[string]string{"id": id})
				f.exnessProblem(w, r, ferr)
				return
			}
		}
	}
	f.record(ctx, action, "success", map[string]string{"id": a.ID, "alias": a.Alias, "enabled": strconv.FormatBool(a.Enabled)})
	writeJSON(w, http.StatusOK, a)
}

func (f *Features) exnessTest(ctx context.Context, w http.ResponseWriter, r *http.Request, id string) {
	if f.Trading == nil {
		problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
		return
	}
	acc, err := f.ExnessAcct.Get(ctx, id)
	if err != nil {
		f.exnessProblem(w, r, err)
		return
	}
	testCtx := ctx
	if f.Engines != nil {
		if err := f.engineReady(owner.WithAccount(ctx, id)); err == nil {
			testCtx = owner.WithAccount(ctx, id)
		} else if err := f.engineReady(ctx); err != nil {
			f.exnessProblem(w, r, err)
			return
		}
	} else if err := f.engineReady(ctx); err != nil {
		f.exnessProblem(w, r, err)
		return
	}
	cred, err := f.ExnessAcct.Credentials(ctx, id)
	if err != nil {
		f.record(ctx, "trading.account.test", "failure", map[string]string{"id": id})
		problem.Write(w, r, http.StatusInternalServerError, problem.CodeInternal, "Stored credentials could not be read")
		return
	}
	hint := acc.AccountType
	if hint == "auto" {
		hint = ""
	}
	var res engineTestResponse
	if _, err := f.Trading.ForwardJSON(testCtx, http.MethodPost, "/v1/trading/accounts/test-connection", engineTestRequest{
		AccountID: cred.AccountID, APIKey: cred.APIKey, APISecret: cred.APISecret, DiscoveryBaseURL: cred.DiscoveryBaseURL, AccountTypeHint: hint,
	}, "", &res); err != nil {
		f.record(ctx, "trading.account.test", "failure", map[string]string{"id": id})
		f.exnessProblem(w, r, scrubUpstreamErr(err, cred.APIKey, cred.APISecret))
		return
	}
	// Never trust the engine to keep credentials out of its free text: scrub before storing or returning.
	res.Message = scrubSecrets(res.Message, cred.APIKey, cred.APISecret)
	updated, err := f.ExnessAcct.RecordTest(ctx, id, exnessacct.TestResult{
		OK: res.OK, Message: res.Message, Currency: res.Currency, Leverage: int(res.Leverage),
		DetectedAccountType: res.DetectedAccountType, SpecsSynced: len(res.Specs) > 0 || len(res.Symbols) > 0,
	})
	if err != nil {
		f.exnessProblem(w, r, err)
		return
	}
	outcome := "success"
	if !res.OK {
		outcome = "failure"
	}
	if acc.IsActive && res.OK && updated.Currency != "" && updated.Currency != acc.Currency {
		// The engine fetched this account's credentials before its currency was known: refresh its rate and currency.
		var out json.RawMessage
		if _, ferr := f.Trading.ForwardJSON(ctx, http.MethodPost, "/v1/trading/accounts/active", map[string]string{"gatewayAccountId": id}, "", &out); ferr != nil && f.Log != nil {
			f.Log.Warn("trading account rate refresh failed", "id", id)
		}
	}
	f.record(ctx, "trading.account.test", outcome, map[string]string{"id": id})
	out := map[string]any{
		"ok": res.OK, "message": res.Message, "account": updated,
		"balance": res.Balance, "equity": res.Equity, "symbols": res.Symbols, "specs": res.Specs,
	}
	if raw, merr := json.Marshal(out); merr == nil {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write(tradingx.RedactJSON([]byte(scrubSecrets(string(raw), cred.APIKey, cred.APISecret))))
		return
	}
	writeJSON(w, http.StatusOK, out)
}

// scrubSecrets replaces every occurrence of the given secret values (also their JSON escaped form) in s.
func scrubSecrets(s string, secrets ...string) string {
	for _, sec := range secrets {
		if len(sec) < 4 {
			continue
		}
		s = strings.ReplaceAll(s, sec, tradingx.Redacted)
		if b, err := json.Marshal(sec); err == nil && len(b) > 2 {
			s = strings.ReplaceAll(s, string(b[1:len(b)-1]), tradingx.Redacted)
		}
	}
	return s
}

// scrubUpstreamErr returns err with secrets removed from an engine problem (other errors pass through).
func scrubUpstreamErr(err error, secrets ...string) error {
	var up *tradingx.UpstreamProblem
	if errors.As(err, &up) {
		cp := *up
		cp.Title, cp.Detail = scrubSecrets(cp.Title, secrets...), scrubSecrets(cp.Detail, secrets...)
		return &cp
	}
	return err
}

// handleInternalTradingAccountCredentials serves GET /internal/trading/accounts/{active|<id>}/credentials to the engine.
func (f *Features) handleInternalTradingAccountCredentials(ctx context.Context, w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		w.Header().Set("Allow", http.MethodGet)
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	if f.ExnessAcct == nil {
		http.Error(w, "account registry unavailable", http.StatusServiceUnavailable)
		return
	}
	rest := strings.TrimPrefix(r.URL.Path, "/internal/trading/accounts/")
	id, ok := strings.CutSuffix(rest, "/credentials")
	if !ok || id == "" || strings.Contains(id, "/") {
		http.NotFound(w, r)
		return
	}
	var cred exnessacct.Credentials
	var err error
	if id == "active" {
		if acctID := owner.AccountFrom(ctx); acctID != "" {
			cred, err = f.ExnessAcct.Credentials(ctx, acctID)
		} else {
			cred, err = f.ExnessAcct.ActiveCredentials(ctx)
		}
	} else {
		cred, err = f.ExnessAcct.Credentials(ctx, id)
	}
	if err != nil {
		f.record(ctx, "trading.account.credentials", "failure", map[string]string{"id": id})
		if errors.Is(err, exnessacct.ErrNotFound) {
			http.Error(w, "account not found", http.StatusNotFound)
			return
		}
		http.Error(w, "failed to read credentials", http.StatusInternalServerError)
		return
	}
	cred.Currency = strings.ToUpper(strings.TrimSpace(cred.Currency))
	cred.AccountUnitsPerUsd = f.accountUnitsPerUsd(cred.Currency)
	f.record(ctx, "trading.account.credentials", "success", map[string]string{"id": cred.ID, "alias": cred.Alias})
	writeJSON(w, http.StatusOK, cred)
}

// unitsPerUSDProvider is satisfied by *fxrate.Service.
type unitsPerUSDProvider interface {
	UnitsPerUSD(currency string) (float64, error)
}

// accountUnitsPerUsd returns the engine's accountUnitsPerUsd for a non-USD, non-USC account currency from the FX
// cache. It returns "" (never a guess) when the currency is empty, USD or USC (the engine knows those itself),
// the FX service is missing, or no fresh rate exists; the engine then shows "-" for money estimates.
func (f *Features) accountUnitsPerUsd(currency string) string {
	if currency == "" || currency == "USD" || currency == "USC" {
		return ""
	}
	p, ok := f.TradingFX.(unitsPerUSDProvider)
	if !ok || p == nil {
		return ""
	}
	v, err := p.UnitsPerUSD(currency)
	if err != nil || v <= 0 || math.IsNaN(v) || math.IsInf(v, 0) {
		return ""
	}
	out := strconv.FormatFloat(v, 'f', 6, 64)
	if strings.Contains(out, ".") {
		out = strings.TrimRight(strings.TrimRight(out, "0"), ".")
	}
	if out == "" || out == "0" {
		return ""
	}
	return out
}

// restoreActive puts the registry back to enabled (optionally) + active after a failed engine call.
// A failed restore is logged and audited instead of being swallowed, since the registry then differs from the engine.
func (f *Features) restoreActive(ctx context.Context, action, id string, enable bool) {
	var rerr error
	if enable {
		_, rerr = f.ExnessAcct.Enable(ctx, id, true)
	}
	if rerr == nil {
		_, rerr = f.ExnessAcct.SetActive(ctx, id)
	}
	if rerr != nil {
		if f.Log != nil {
			f.Log.Error("trading account registry restore failed", "action", action, "id", id, "err", rerr.Error())
		}
		f.record(ctx, action, "failure", map[string]string{"id": id, "error": "restore_failed"})
	}
}
