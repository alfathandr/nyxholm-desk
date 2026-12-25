package server

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/mcptoken"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/middleware"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

// MCPTradingPath is the public Streamable HTTP endpoint (bearer token, not session gated).
const MCPTradingPath = "/mcp/trading"

var mcpProtocolVersions = []string{"2025-06-18", "2025-03-26"}

// TradingMCPAdminHandler serves /v1/trading/mcp/... for the signed-in owner (wrapped by Access and Session gates).
func (f *Features) TradingMCPAdminHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.MCPTokens == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "mcp_not_configured", "MCP tokens are not configured")
			return
		}
		ctx := httpctx.With(r.Context(), r, w)
		rest := strings.Trim(strings.TrimPrefix(r.URL.Path, "/v1/trading/mcp"), "/")
		parts := []string{}
		if rest != "" {
			parts = strings.Split(rest, "/")
		}
		switch {
		case len(parts) == 1 && parts[0] == "tokens" && r.Method == http.MethodGet:
			f.mcpList(ctx, w, r)
		case len(parts) == 1 && parts[0] == "tokens" && r.Method == http.MethodPost:
			f.mcpCreate(ctx, w, r)
		case len(parts) == 3 && parts[0] == "tokens" && parts[2] == "revoke" && r.Method == http.MethodPost:
			f.mcpRevoke(ctx, w, r, parts[1])
		case len(parts) == 1 && parts[0] == "status" && r.Method == http.MethodGet:
			f.mcpStatus(ctx, w, r)
		case len(parts) == 1 && (parts[0] == "tokens" || parts[0] == "status"),
			len(parts) == 3 && parts[0] == "tokens" && parts[2] == "revoke":
			problem.MethodNotAllowed(w, r, "GET, POST")
		default:
			problem.NotFound(w, r)
		}
	})
}

func (f *Features) mcpList(ctx context.Context, w http.ResponseWriter, r *http.Request) {
	list, err := f.MCPTokens.List(ctx)
	if err != nil {
		problem.Write(w, r, http.StatusInternalServerError, problem.CodeInternal, "Failed to list tokens")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"tokens": list})
}

func (f *Features) mcpCreate(ctx context.Context, w http.ResponseWriter, r *http.Request) {
	var in struct {
		Name  string `json:"name"`
		Scope string `json:"scope"`
	}
	if err := json.NewDecoder(io.LimitReader(r.Body, 8<<10)).Decode(&in); err != nil {
		problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
		return
	}
	t, plain, err := f.MCPTokens.Create(ctx, in.Name, in.Scope)
	if errors.Is(err, mcptoken.ErrInvalid) {
		problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Name is required and scope must be read_only or read_backtest_proposals")
		return
	}
	if err != nil {
		problem.Write(w, r, http.StatusInternalServerError, problem.CodeInternal, "Failed to create token")
		return
	}
	f.record(ctx, "trading.mcp.token.create", "success", map[string]string{"id": t.ID, "scope": t.Scope})
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusCreated, map[string]any{"token": plain, "tokenInfo": t})
}

func (f *Features) mcpRevoke(ctx context.Context, w http.ResponseWriter, r *http.Request, id string) {
	t, err := f.MCPTokens.Revoke(ctx, id)
	if errors.Is(err, mcptoken.ErrNotFound) {
		problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Token not found")
		return
	}
	if err != nil {
		problem.Write(w, r, http.StatusInternalServerError, problem.CodeInternal, "Failed to revoke token")
		return
	}
	f.record(ctx, "trading.mcp.token.revoke", "success", map[string]string{"id": id})
	writeJSON(w, http.StatusOK, map[string]any{"tokenInfo": t})
}

func (f *Features) mcpStatus(ctx context.Context, w http.ResponseWriter, r *http.Request) {
	base := ""
	if f.AppOrigin != nil {
		base = f.AppOrigin.Scheme + "://" + f.AppOrigin.Host
	}
	reachable := false
	if f.Trading != nil {
		hc, cancel := context.WithTimeout(ctx, 3*time.Second)
		reachable = f.Trading.Health(hc) == nil
		cancel()
	}
	toks, err := f.MCPTokens.List(ctx)
	if err != nil {
		problem.Write(w, r, http.StatusInternalServerError, problem.CodeInternal, "Failed to read status")
		return
	}
	active := 0
	for _, t := range toks {
		if t.RevokedAt == 0 {
			active++
		}
	}
	calls, err := f.MCPTokens.Recent(ctx, 20)
	if err != nil {
		problem.Write(w, r, http.StatusInternalServerError, problem.CodeInternal, "Failed to read status")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"url":              base + MCPTradingPath,
		"serverReachable":  reachable,
		"protocolVersions": mcpProtocolVersions,
		"recentCalls":      calls,
		"tokens":           len(toks),
		"activeTokens":     active,
	})
}

func bearerToken(r *http.Request) string {
	h := strings.TrimSpace(r.Header.Get("Authorization"))
	if len(h) < 8 || !strings.EqualFold(h[:7], "bearer ") {
		return ""
	}
	return strings.TrimSpace(h[7:])
}

func mcpUnauthorized(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("WWW-Authenticate", `Bearer realm="nyxholm-trading-mcp"`)
	problem.Write(w, r, http.StatusUnauthorized, problem.CodeUnauthenticated, "Missing, invalid or revoked MCP token")
}

// parseRPC extracts method and tool name from a JSON-RPC body (best effort; batches use the first item).
func parseRPC(body []byte) (method, tool string) {
	body = []byte(strings.TrimSpace(string(body)))
	if len(body) == 0 {
		return "", ""
	}
	if body[0] == '[' {
		var arr []json.RawMessage
		if json.Unmarshal(body, &arr) != nil || len(arr) == 0 {
			return "", ""
		}
		body = arr[0]
	}
	var m struct {
		Method string `json:"method"`
		Params struct {
			Name string `json:"name"`
		} `json:"params"`
	}
	if json.Unmarshal(body, &m) != nil {
		return "", ""
	}
	if m.Method == "tools/call" {
		tool = m.Params.Name
	}
	if len(m.Method) > 80 {
		m.Method = m.Method[:80]
	}
	if len(tool) > 80 {
		tool = tool[:80]
	}
	return m.Method, tool
}

// TradingMCPHandler is the bearer-token protected Streamable HTTP proxy to the engine MCP server.
func (f *Features) TradingMCPHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.Method {
		case http.MethodGet, http.MethodPost, http.MethodDelete:
		default:
			problem.MethodNotAllowed(w, r, "GET, POST, DELETE")
			return
		}
		if f.MCPTokens == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "mcp_not_configured", "MCP is not configured")
			return
		}
		plain := bearerToken(r)
		if plain == "" {
			mcpUnauthorized(w, r)
			return
		}
		tok, err := f.MCPTokens.Lookup(r.Context(), plain)
		if errors.Is(err, mcptoken.ErrUnauth) {
			mcpUnauthorized(w, r)
			return
		}
		if err != nil {
			problem.Write(w, r, http.StatusInternalServerError, problem.CodeInternal, "Token lookup failed")
			return
		}
		if !f.MCPTokens.Allow(tok.ID) {
			w.Header().Set("Retry-After", "60")
			problem.Write(w, r, http.StatusTooManyRequests, "rate_limited", "Too many MCP requests")
			return
		}
		if f.Trading == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
			return
		}
		var body []byte
		if r.Method == http.MethodPost {
			body, err = io.ReadAll(r.Body)
			if err != nil {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid request body")
				return
			}
		}
		method, tool := parseRPC(body)
		if method == "" {
			method = r.Method
		}
		start := time.Now()
		status := f.Trading.ProxyMCP(w, r, tok.Scope, tok.ID, body)
		bg := context.WithoutCancel(r.Context())
		_ = f.MCPTokens.Touch(bg, tok.ID, middleware.ClientIP(r))
		_ = f.MCPTokens.LogCall(bg, mcptoken.Call{
			TokenID: tok.ID, Method: method, Tool: tool, Status: status, LatencyMS: time.Since(start).Milliseconds(),
		})
	})
}
