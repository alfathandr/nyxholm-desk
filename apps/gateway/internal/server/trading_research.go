package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/exnessacct"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

const researchBodyMaxBytes = 64 << 10

// researchRoute reports whether method+path is one of the research journal routes the engine
// serves (app/research/api.py). Anything else answers 404/405 at the Gateway, so the passthrough
// cannot be used to reach other engine paths.
func researchRoute(method, path string) (ok bool, allow string) {
	seg := strings.Split(strings.Trim(path, "/"), "/")
	// seg[0..1] == "v1","trading"
	if len(seg) < 3 || seg[0] != "v1" || seg[1] != "trading" {
		return false, ""
	}
	rest := seg[2:]
	for _, s := range rest {
		if s == "" || s == "." || s == ".." {
			return false, ""
		}
	}
	get := method == http.MethodGet || method == http.MethodHead
	switch rest[0] {
	case "journal":
		switch {
		case len(rest) == 1:
			return get, "GET, HEAD"
		case len(rest) == 2 && rest[1] == "generate":
			return method == http.MethodPost, "POST"
		case len(rest) == 2:
			return get, "GET, HEAD"
		}
	case "hypotheses":
		switch {
		case len(rest) == 1:
			return get, "GET, HEAD"
		case len(rest) == 3:
			switch rest[2] {
			case "propose", "accept", "retire", "attach-backtest":
				return method == http.MethodPost, "POST"
			}
		}
	case "playbook":
		switch len(rest) {
		case 1:
			return get || method == http.MethodPost, "GET, HEAD, POST"
		case 2:
			return method == http.MethodDelete, "DELETE"
		}
	}
	return false, ""
}

// TradingResearchHandler proxies the AI Daily Research Journal routes to trading-engine:
// GET /v1/trading/journal[/{date}], POST /v1/trading/journal/generate, GET /v1/trading/hypotheses,
// POST /v1/trading/hypotheses/{id}/{propose|accept|retire|attach-backtest},
// GET|POST /v1/trading/playbook and DELETE /v1/trading/playbook/{id}. The query string
// (accountKey, from, to, status) is forwarded verbatim; bodies are capped and must be JSON.
func (f *Features) TradingResearchHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.Trading == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
			return
		}
		ok, allow := researchRoute(r.Method, r.URL.Path)
		if !ok {
			if allow == "" {
				problem.Write(w, r, http.StatusNotFound, "not_found", "Not Found")
				return
			}
			w.Header().Set("Allow", allow)
			problem.Write(w, r, http.StatusMethodNotAllowed, "method_not_allowed", "Method Not Allowed")
			return
		}
		upstreamMethod := r.Method
		if r.Method == http.MethodHead {
			upstreamMethod = http.MethodGet
		}
		rawQuery := r.URL.RawQuery
		if key := strings.TrimSpace(r.URL.Query().Get("accountKey")); key == "default" {
			// "default" is the research key of the demo simulator (ADR-0020). It only means something while the
			// active account is the demo, so it becomes "active" there and is refused while a real account is active.
			ctx := httpctx.With(r.Context(), r, w)
			var st api.TradingStatus
			if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/status", nil, "", &st); err != nil {
				var pe *problem.Error
				if errors.As(mapTradingErr(err), &pe) {
					problem.Write(w, r, pe.Status, pe.Code, pe.Title)
				}
				return
			}
			if st.Mode == api.Real {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest,
					"accountKey \"default\" hanya untuk akun demo. Akun real sedang aktif, pakai \"active\" atau id akun.")
				return
			}
			q := r.URL.Query()
			q.Set("accountKey", "active")
			rawQuery = q.Encode()
		} else if key != "" && key != "active" {
			if f.ExnessAcct == nil {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "accountKey tidak valid")
				return
			}
			if _, err := f.ExnessAcct.Get(r.Context(), key); err != nil {
				if errors.Is(err, exnessacct.ErrNotFound) {
					problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "accountKey tidak dikenal")
				} else {
					problem.Write(w, r, http.StatusInternalServerError, problem.CodeInternal, "Gagal memeriksa akun")
				}
				return
			}
		}
		path := r.URL.EscapedPath()
		if rawQuery != "" {
			path += "?" + rawQuery
		}

		var body any
		if r.Method == http.MethodPost {
			raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, researchBodyMaxBytes))
			if err != nil {
				var mbe *http.MaxBytesError
				if errors.As(err, &mbe) {
					problem.Write(w, r, http.StatusRequestEntityTooLarge, "payload_too_large", "Request body is too large")
					return
				}
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid request body")
				return
			}
			if trimmed := strings.TrimSpace(string(raw)); trimmed != "" {
				if !json.Valid(raw) {
					problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
					return
				}
				body = json.RawMessage(raw)
			}
		}

		ctx := httpctx.With(r.Context(), r, w)
		var out json.RawMessage
		status, err := f.Trading.ForwardJSON(ctx, upstreamMethod, path, body, "", &out)
		if err != nil {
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

		w.Header().Set("Cache-Control", "no-store")
		if r.Method == http.MethodHead {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			return
		}
		if status < 200 || status > 299 {
			status = http.StatusOK
		}
		writeJSON(w, status, out)
	})
}
