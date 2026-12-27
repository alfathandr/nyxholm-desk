package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/engines"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

// userTradingReads are the engine reads an admin may make about another user. There is no write among them: an
// admin cannot trade on the account of a user.
var userTradingReads = map[string]bool{
	"status": true, "account": true, "positions": true, "orders": true, "history": true,
	"risk-limits": true, "performance/summary": true, "python-bots": true,
	// The names of the bots behind the positions and the history.
	"python-bots/chart-activity": true, "python-bots/trades": true,
	// The rules of the bots the user imported.
	"python-bots/custom": true,
	"journal":            true,
}

// journalTradeRe is one trade in the journal, which carries its price path and the notes of the user.
var journalTradeRe = regexp.MustCompile(`^journal/[A-Za-z0-9_-]{1,64}$`)

// userTradingSummary is one row of the admin's user list. Values the engine did not send are null.
type userTradingSummary struct {
	UserID       string  `json:"userId"`
	EngineState  string  `json:"engineState"`
	EngineMemory int64   `json:"engineMemoryBytes"`
	Restarts     int     `json:"engineRestarts"`
	AccountAlias string  `json:"accountAlias"`
	AccountMode  string  `json:"accountMode"`
	Currency     *string `json:"currency"`
	Balance      *string `json:"balance"`
	Equity       *string `json:"equity"`
	FloatingPnL  *string `json:"floatingPnl"`
	RealizedPnL  *string `json:"realizedPnlToday"`
	Positions    *int    `json:"openPositionsCount"`
}

// UsersTradingHandler serves GET /v1/users/trading: the engine and the balance of every user with an engine.
func (f *Features) UsersTradingHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.Engines == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
			return
		}
		ids, err := f.Engines.Owners(r.Context())
		if err != nil {
			problem.Respond(f.Log)(w, r, err)
			return
		}
		items := make([]userTradingSummary, len(ids))
		sem := make(chan struct{}, 6)
		var wg sync.WaitGroup
		for i, id := range ids {
			wg.Go(func() {
				sem <- struct{}{}
				defer func() { <-sem }()
				items[i] = f.userTradingSummary(owner.With(r.Context(), id), id)
			})
		}
		wg.Wait()
		_, free := f.Engines.Status("")
		writeJSON(w, http.StatusOK, map[string]any{"items": items, "serverMemoryAvailableBytes": free})
	})
}

func (f *Features) userTradingSummary(ctx context.Context, id string) userTradingSummary {
	st, _ := f.Engines.Status(id)
	out := userTradingSummary{UserID: id, EngineState: st.State, EngineMemory: st.RSSBytes, Restarts: st.Restarts}
	a, err := f.ExnessAcct.Active(ctx)
	if err != nil {
		return out
	}
	out.AccountAlias, out.AccountMode = a.Alias, a.Mode
	if st.State == engines.StateNoMemory {
		return out
	}
	ctx, cancel := context.WithTimeout(ctx, 4*time.Second)
	defer cancel()
	var acc struct {
		Currency    *string `json:"currency"`
		Balance     *string `json:"balance"`
		Equity      *string `json:"equity"`
		FloatingPnL *string `json:"floatingPnl"`
		RealizedPnL *string `json:"realizedPnlToday"`
		Positions   *int    `json:"openPositionsCount"`
	}
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/account", nil, "", &acc); err != nil {
		return out
	}
	out.EngineState = engines.StateRunning // it answered, and the supervisor reports only every few seconds
	out.Currency, out.Balance, out.Equity = acc.Currency, acc.Balance, acc.Equity
	out.FloatingPnL, out.RealizedPnL, out.Positions = acc.FloatingPnL, acc.RealizedPnL, acc.Positions
	return out
}

// UserTradingHandler serves GET /v1/users/{id}/trading/{read}: the read-only view of another user's engine.
func (f *Features) UserTradingHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.Trading == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
			return
		}
		id := r.PathValue("id")
		read := strings.TrimPrefix(r.URL.Path, "/v1/users/"+id+"/trading/")
		if r.Method != http.MethodGet && r.Method != http.MethodHead {
			problem.MethodNotAllowed(w, r, "GET, HEAD")
			return
		}
		u, err := f.St.GetUser(r.Context(), id)
		if err != nil || (!userTradingReads[read] && !journalTradeRe.MatchString(read)) {
			problem.NotFound(w, r)
			return
		}
		if ok, err := f.Auth.HasEngine(r.Context(), &u); err != nil {
			problem.Respond(f.Log)(w, r, err)
			return
		} else if !ok {
			problem.Write(w, r, http.StatusConflict, "no_exness_account", "Pengguna ini belum punya akun Exness.")
			return
		}
		path := "/v1/trading/" + read
		if r.URL.RawQuery != "" {
			path += "?" + r.URL.RawQuery
		}
		var out json.RawMessage
		if _, err := f.Trading.ForwardJSON(owner.With(r.Context(), id), http.MethodGet, path, nil, "", &out); err != nil {
			var up *tradingx.UpstreamProblem
			if errors.As(err, &up) {
				msg := up.Title
				if up.Detail != "" {
					msg = up.Detail
				}
				problem.Write(w, r, up.Status, up.Code, msg)
				return
			}
			problem.Write(w, r, http.StatusBadGateway, "trading_unavailable", "Trading engine is unreachable")
			return
		}
		writeJSON(w, http.StatusOK, out)
	})
}
