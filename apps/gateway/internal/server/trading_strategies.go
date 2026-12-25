package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"strings"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

// maxStrategyBodyBytes bounds strategy markdown uploads (engine caps markdown at 60k chars).
const maxStrategyBodyBytes = 256 << 10

var (
	strategyProfileKeyRe = regexp.MustCompile(`^(standard_cent|standard|pro|raw_spread|zero)$`)
	strategyProposalIDRe = regexp.MustCompile(`^[A-Za-z0-9_-]{1,64}$`)
	strategyInstrumentRe = regexp.MustCompile(`^[A-Za-z0-9._/-]{1,20}$`)
)

// strategyRoute resolves a /v1/trading/strategies sub-path to the allowed method, the engine path,
// and the audit action name ("" for reads). ok=false means 404.
func strategyRoute(rest string) (method, enginePath, action string, ok bool) {
	const base = "/v1/trading/strategies"
	parts := []string{}
	if rest != "" {
		parts = strings.Split(rest, "/")
	}
	switch {
	case len(parts) == 0:
		return http.MethodGet, base, "", true
	case len(parts) == 1 && parts[0] == "general":
		return http.MethodPut, base + "/general", "trading.strategy.general.save", true
	case len(parts) == 1 && parts[0] == "preview":
		return http.MethodGet, base + "/preview", "", true
	case len(parts) == 1 && parts[0] == "proposals":
		return http.MethodPost, base + "/proposals", "trading.strategy.proposal.create", true
	case len(parts) == 1 && parts[0] == "import":
		return http.MethodPost, base + "/import", "trading.strategy.import", true
	case len(parts) == 2 && parts[0] == "profiles" && strategyProfileKeyRe.MatchString(parts[1]):
		return http.MethodPut, base + "/profiles/" + parts[1], "trading.strategy.profile.save", true
	case len(parts) == 3 && parts[0] == "proposals" && strategyProposalIDRe.MatchString(parts[1]) &&
		(parts[2] == "accept" || parts[2] == "reject"):
		return http.MethodPost, base + "/proposals/" + url.PathEscape(parts[1]) + "/" + parts[2],
			"trading.strategy.proposal." + parts[2], true
	}
	return "", "", "", false
}

// TradingStrategiesHandler proxies the strategy document store of trading-engine:
//
//	GET  /v1/trading/strategies                                  documents + proposals
//	PUT  /v1/trading/strategies/general                          {markdown, expectedVersion}
//	PUT  /v1/trading/strategies/profiles/{profileKey}            {markdown, expectedVersion}
//	GET  /v1/trading/strategies/preview?profileKey=&instrument=  compiled prompt preview
//	POST /v1/trading/strategies/proposals                        {scope, profileKey?, markdown, rationale}
//	POST /v1/trading/strategies/proposals/{id}/accept|reject
//	POST /v1/trading/strategies/import                           {scope, profileKey?, markdown}
func (f *Features) TradingStrategiesHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.Trading == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
			return
		}
		rest := strings.Trim(strings.TrimPrefix(r.URL.Path, "/v1/trading/strategies"), "/")
		method, path, action, ok := strategyRoute(rest)
		if !ok {
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
			return
		}
		if r.Method != method {
			w.Header().Set("Allow", method)
			problem.Write(w, r, http.StatusMethodNotAllowed, "method_not_allowed", "Method Not Allowed")
			return
		}
		ctx := httpctx.With(r.Context(), r, w)

		if strings.HasSuffix(path, "/preview") {
			q := url.Values{}
			if pk := strings.TrimSpace(r.URL.Query().Get("profileKey")); pk != "" {
				if !strategyProfileKeyRe.MatchString(pk) {
					problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid profileKey")
					return
				}
				q.Set("profileKey", pk)
			}
			if inst := strings.TrimSpace(r.URL.Query().Get("instrument")); inst != "" {
				if !strategyInstrumentRe.MatchString(inst) {
					problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid instrument")
					return
				}
				q.Set("instrument", inst)
			}
			if enc := q.Encode(); enc != "" {
				path += "?" + enc
			}
		}

		var body any
		if method != http.MethodGet {
			raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxStrategyBodyBytes))
			trimmed := strings.TrimSpace(string(raw))
			switch {
			case err != nil:
				problem.Write(w, r, http.StatusRequestEntityTooLarge, "payload_too_large", "Strategy payload is too large")
				return
			case trimmed == "" && (strings.HasSuffix(path, "/accept") || strings.HasSuffix(path, "/reject")):
				body = nil
			case trimmed == "" || !json.Valid(raw):
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
				return
			default:
				body = json.RawMessage(raw)
			}
		}

		var out json.RawMessage
		status, err := f.Trading.ForwardJSON(ctx, method, path, body, "", &out)
		if err != nil {
			if action != "" {
				f.record(ctx, action, "failure", nil)
			}
			var up *tradingx.UpstreamProblem
			if errors.As(err, &up) {
				msg := up.Title
				if up.Detail != "" {
					msg = up.Detail
				}
				problem.Write(w, r, up.Status, up.Code, msg)
				return
			}
			var pe *problem.Error
			if errors.As(err, &pe) {
				problem.Write(w, r, pe.Status, pe.Code, pe.Title)
				return
			}
			problem.Write(w, r, http.StatusBadGateway, "trading_unavailable", "Trading engine is unavailable")
			return
		}
		if action != "" {
			f.record(ctx, action, "success", nil)
		}
		if status < 200 || status > 299 {
			status = http.StatusOK
		}
		w.Header().Set("Cache-Control", "no-store")
		writeJSON(w, status, out)
	})
}
