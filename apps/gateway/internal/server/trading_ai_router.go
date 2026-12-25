package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"reflect"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

// tradingAIRouters holds one router per Features instance (status cache, event ring buffer, hooks).
var tradingAIRouters sync.Map // *Features -> *tradingx.AIRouter

func (f *Features) tradingAIRouter() *tradingx.AIRouter {
	if v, ok := tradingAIRouters.Load(f); ok {
		return v.(*tradingx.AIRouter)
	}
	rt := tradingx.NewAIRouter(f.St.DB, &tradingRouterRuntime{f: f})
	v, _ := tradingAIRouters.LoadOrStore(f, rt)
	return v.(*tradingx.AIRouter)
}

// TradingAIRouter exposes the router so other components (e.g. desk events) can register hooks.
func (f *Features) TradingAIRouter() *tradingx.AIRouter { return f.tradingAIRouter() }

// tradingRouterRuntime executes router attempts via the official paths: Hermes profile
// OpenAI-compatible chat, or the subscription CLI over SSH on a monitored host.
type tradingRouterRuntime struct{ f *Features }

// hermesReasoningEffort maps router efforts onto OpenAI-compatible reasoning_effort values.
func hermesReasoningEffort(effort string) string {
	if effort == tradingx.EffortThinking {
		return tradingx.EffortHigh
	}
	return effort
}

func (rt *tradingRouterRuntime) Call(ctx context.Context, call tradingx.AIRouterCall) (tradingx.AIRouterRuntimeResult, error) {
	if call.Transport == tradingx.AIModeCLI {
		return rt.callCLI(ctx, call)
	}
	return rt.callHermes(ctx, call)
}

func (rt *tradingRouterRuntime) callCLI(ctx context.Context, call tradingx.AIRouterCall) (tradingx.AIRouterRuntimeResult, error) {
	f := rt.f
	cfg := call.Base
	if f.Mon == nil || f.SSH == nil {
		return tradingx.AIRouterRuntimeResult{}, errors.New("ssh backend unavailable")
	}
	hops, ok := f.Mon.Hops(cfg.CLIHostID)
	if !ok {
		return tradingx.AIRouterRuntimeResult{}, errors.New("selected ssh host not found")
	}
	cmd, err := tradingx.BuildCLICommandFor(cfg, call.Model, call.Effort)
	if err != nil {
		return tradingx.AIRouterRuntimeResult{}, err
	}
	timeout := 90 * time.Second
	if dl, ok := ctx.Deadline(); ok {
		timeout = time.Until(dl)
	}
	prompt := tradingx.BuildCLIPrompt(call.SystemPrompt, []tradingx.AIMessage{{Role: "user", Content: call.UserPayload}})
	res := f.SSH.Exec(ctx, hops, cmd, prompt, timeout)
	if res.Error != "" {
		return tradingx.AIRouterRuntimeResult{}, &tradingx.AIRuntimeError{Message: "ssh cli failed: " + res.Error}
	}
	clean := strings.TrimSpace(tradingx.StripANSI(res.Output))
	if res.ExitCode != 0 {
		detail := fmt.Sprintf("cli exited with status %d", res.ExitCode)
		if clean != "" {
			snippet := clean
			if len(snippet) > 300 {
				snippet = snippet[:300]
			}
			detail = fmt.Sprintf("%s: %s", detail, snippet)
		}
		return tradingx.AIRouterRuntimeResult{}, &tradingx.AIRuntimeError{Message: detail}
	}
	model := strings.TrimSpace(call.Model)
	if model == "" {
		model = strings.TrimSpace(cfg.CLIModel)
	}
	if model == "" {
		model = cfg.CLITool
	}
	return tradingx.AIRouterRuntimeResult{
		Content:       clean,
		EngineType:    tradingx.AIModeCLI,
		ModelName:     model,
		ProviderLabel: f.tradingCLIProviderLabel(ctx, cfg, call.Model),
	}, nil
}

func (f *Features) tradingCLIProviderLabel(ctx context.Context, cfg tradingx.AIConfig, modelOverride string) string {
	toolLabel := cfg.CLITool
	for _, p := range tradingx.CLIPresets() {
		if p.ID == cfg.CLITool {
			toolLabel = p.Label
			break
		}
	}
	if cfg.CLITool == tradingx.CLIToolCustom && cfg.CLIBinary != "" {
		toolLabel = cfg.CLIBinary
	}
	model := strings.TrimSpace(modelOverride)
	if model == "" {
		model = cfg.CLIModel
	}
	if model != "" {
		toolLabel = fmt.Sprintf("%s (%s)", toolLabel, model)
	}
	hostLabel := cfg.CLIHostID
	if f.Mon != nil {
		if list, err := f.Mon.List(ctx); err == nil {
			for _, h := range list {
				if h.HostID == cfg.CLIHostID && h.Label != "" {
					hostLabel = h.Label
					break
				}
			}
		}
	}
	return fmt.Sprintf("CLI: %s @ %s", toolLabel, hostLabel)
}

func (rt *tradingRouterRuntime) callHermes(ctx context.Context, call tradingx.AIRouterCall) (tradingx.AIRouterRuntimeResult, error) {
	f := rt.f
	cfg := call.Base
	// A slot may name its own Hermes profile (for example one where Anthropic is logged in); the
	// Trading profile stays the default. The Trading module is only required on the default profile.
	profileID := cfg.HermesProfileID
	explicitProfile := strings.TrimSpace(call.ProfileID) != ""
	if explicitProfile {
		profileID = strings.TrimSpace(call.ProfileID)
	}
	prof, ok := f.resolveTradingHermesProfile(ctx, profileID)
	if !ok {
		if explicitProfile {
			return tradingx.AIRouterRuntimeResult{}, fmt.Errorf("hermes profile %q not found (profile not found)", profileID)
		}
		return tradingx.AIRouterRuntimeResult{}, errors.New("no hermes profile configured")
	}
	if !explicitProfile && !hermesx.HasModule(prof.Modules, hermesx.ModuleTrading) {
		return tradingx.AIRouterRuntimeResult{}, fmt.Errorf("Hermes profile %q does not have the Trading module enabled", prof.Name)
	}
	userMsg, _ := json.Marshal(map[string]string{"role": "user", "content": call.UserPayload})
	sysPrompt := call.SystemPrompt
	if ps := strings.TrimSpace(prof.SystemPrompt); ps != "" {
		sysPrompt = ps + "\n\n--- NYXHOLM TRADING ENGINE AUTHORITATIVE MANDATE & RUNTIME PROTOCOL (TAKES PRECEDENCE) ---\n" + call.SystemPrompt
	}
	opts := map[string]any{}
	if call.Effort != "" {
		opts["reasoning_effort"] = hermesReasoningEffort(call.Effort)
	} else {
		switch strings.ToLower(strings.TrimSpace(prof.ReasoningEffort)) {
		case "off":
			opts["reasoning"] = map[string]any{"enabled": false}
		case "minimal", "low":
			opts["reasoning_effort"] = strings.ToLower(strings.TrimSpace(prof.ReasoningEffort))
		default:
			// Cap realtime trading cycle reasoning effort at "low" so Autopilot responds in seconds.
			opts["reasoning_effort"] = "low"
		}
	}
	model, provider := strings.TrimSpace(call.Model), strings.TrimSpace(call.Provider)
	if model == "" {
		model, provider = cfg.HermesModel, cfg.HermesProvider
	}
	disableArtifacts := false
	comp, err := f.Hermes.CompleteChat(ctx, prof.ID, hermesx.ChatStreamRequest{
		Model:             model,
		Provider:          provider,
		ModelOptions:      opts,
		System:            sysPrompt,
		EnableArtifacts:   &disableArtifacts,
		SkipModuleContext: true,
		Messages:          []json.RawMessage{userMsg},
	})
	if err != nil {
		var up *hermesx.UpstreamError
		if errors.As(err, &up) {
			return tradingx.AIRouterRuntimeResult{}, &tradingx.AIRuntimeError{Status: up.Status, Message: "hermes advise failed: " + up.Body}
		}
		return tradingx.AIRouterRuntimeResult{}, fmt.Errorf("hermes advise failed: %w", err)
	}
	var msg struct {
		Content string `json:"content"`
	}
	_ = json.Unmarshal(comp.Message, &msg)
	active := strings.TrimSpace(comp.Model)
	for _, cand := range []string{model, prof.DefaultModel} {
		if active == "" {
			active = strings.TrimSpace(cand)
		}
	}
	label := fmt.Sprintf("Hermes: %s", prof.Name)
	if active != "" {
		label = fmt.Sprintf("Hermes: %s (%s)", prof.Name, active)
	}
	return tradingx.AIRouterRuntimeResult{
		Content:       strings.TrimSpace(msg.Content),
		EngineType:    tradingx.AIModeHermes,
		ModelName:     active,
		ProviderLabel: label,
		Usage:         comp.Usage,
		Provider:      provider,
		ProfileID:     prof.ID,
		ProfileName:   prof.Name,
	}, nil
}

type tradingAIRoutePrecheck struct {
	transport    string
	primaryModel string
	status       int // 0 = ok; 204 = no Hermes profile (engine falls back)
	detail       string
}

// precheckTradingAIRoute validates the transport of role before any model attempt, keeping the
// legacy status codes (204 no Hermes profile, 403 Trading module off, 503/400 SSH host issues).
func (f *Features) precheckTradingAIRoute(ctx context.Context, router *tradingx.AIRouter, role string, cfg tradingx.AIConfig) tradingAIRoutePrecheck {
	rcfg, err := router.Config(ctx)
	if err != nil {
		rcfg = tradingx.LegacyRouterConfig()
	}
	rr := rcfg.Roles[role]
	out := tradingAIRoutePrecheck{transport: rr.Transport}
	if out.transport == tradingx.RouterTransportInherit {
		out.transport = cfg.Mode
	}
	if out.transport != tradingx.AIModeCLI {
		out.transport = tradingx.AIModeHermes
	}
	legacyPrimary := rr.PrimaryModel == tradingx.ModelCustom && rr.CustomModelID == ""
	slotID, slotCustom := tradingx.SplitCustomSlot(rr.PrimaryModel)
	switch {
	case slotCustom:
		out.primaryModel = slotID
	case !legacyPrimary && rr.PrimaryModel == tradingx.ModelCustom:
		out.primaryModel = rr.CustomModelID
	case !legacyPrimary:
		out.primaryModel = rr.PrimaryModel
	}
	if out.transport == tradingx.AIModeCLI {
		if legacyPrimary {
			out.primaryModel = strings.TrimSpace(cfg.CLIModel)
			if out.primaryModel == "" {
				out.primaryModel = cfg.CLITool
			}
		}
		if f.Mon == nil || f.SSH == nil {
			out.status, out.detail = http.StatusServiceUnavailable, "ssh backend unavailable"
			return out
		}
		if _, ok := f.Mon.Hops(cfg.CLIHostID); !ok {
			out.status, out.detail = http.StatusBadRequest, "selected ssh host not found"
		}
		return out
	}
	prof, ok := f.resolveTradingHermesProfile(ctx, cfg.HermesProfileID)
	if !ok {
		out.status = http.StatusNoContent
		return out
	}
	if legacyPrimary {
		out.primaryModel = strings.TrimSpace(cfg.HermesModel)
		if out.primaryModel == "" {
			out.primaryModel = strings.TrimSpace(prof.DefaultModel)
		}
	}
	if !hermesx.HasModule(prof.Modules, hermesx.ModuleTrading) {
		out.status = http.StatusForbidden
		out.detail = fmt.Sprintf("Hermes profile %q does not have the Trading module enabled", prof.Name)
	}
	return out
}

type tradingAIRouterConfigResponse struct {
	Config   tradingx.AIRouterConfig   `json:"config"`
	Catalog  []tradingx.AIRouterModel  `json:"catalog"`
	Presets  []tradingx.AIRouterPreset `json:"presets"`
	Roles    []tradingx.AIRouterRole   `json:"roles"`
	Statuses []tradingx.AIModelStatus  `json:"statuses"`
	Events   []tradingx.AIRouterEvent  `json:"events"`
	Legacy   tradingx.AIConfig         `json:"legacy"`
}

type tradingAIRouterPutRequest struct {
	Preset    string                          `json:"preset"`
	Roles     map[string]tradingx.AIRoleRoute `json:"roles"`
	UseLegacy bool                            `json:"useLegacy"`
	Revision  int64                           `json:"revision"`
}

type tradingAIRouterTestResponse struct {
	OK           bool                       `json:"ok"`
	Role         string                     `json:"role"`
	Model        string                     `json:"model,omitempty"`
	ModelLabel   string                     `json:"modelLabel,omitempty"`
	ModelName    string                     `json:"modelName,omitempty"`
	Effort       string                     `json:"effort,omitempty"`
	Transport    string                     `json:"transport,omitempty"`
	LatencyMs    int64                      `json:"latencyMs"`
	FallbackUsed bool                       `json:"fallbackUsed"`
	Attempts     []tradingx.AIRouterAttempt `json:"attempts"`
	Reply        string                     `json:"reply,omitempty"`
	Detail       string                     `json:"detail"`
	Slot         string                     `json:"slot,omitempty"`
	Provider     string                     `json:"provider,omitempty"`  // Hermes provider the call used
	ProfileID    string                     `json:"profileId,omitempty"` // Hermes profile that served it
	Profile      string                     `json:"profile,omitempty"`
	ErrorKind    string                     `json:"errorKind,omitempty"` // quota | config | network | timeout | unavailable | error
	Error        string                     `json:"error,omitempty"`     // raw error text of the last failed attempt
	Probe        *tradingAIRouterProbe      `json:"probe,omitempty"`     // Hermes agent reachability, set on failure
}

// tradingAIRouterProbe separates "the Hermes agent is down" from "only this model/provider path is
// not served": it is a cheap health call that needs no model.
type tradingAIRouterProbe struct {
	ProfileID  string `json:"profileId"`
	Profile    string `json:"profile"`
	Reachable  bool   `json:"reachable"`
	LatencyMs  int    `json:"latencyMs"`
	Error      string `json:"error,omitempty"`
	Provider   string `json:"provider,omitempty"`
	Configured *bool  `json:"providerConfigured,omitempty"`
	InCatalog  *bool  `json:"modelInCatalog,omitempty"`
}

func (f *Features) buildTradingAIRouterResponse(ctx context.Context, router *tradingx.AIRouter) (tradingAIRouterConfigResponse, error) {
	cfg, err := router.Config(ctx)
	if err != nil {
		return tradingAIRouterConfigResponse{}, err
	}
	legacy, err := tradingx.LoadAIConfig(ctx, f.St.DB)
	if err != nil {
		return tradingAIRouterConfigResponse{}, err
	}
	events := router.Events()
	if events == nil {
		events = []tradingx.AIRouterEvent{}
	}
	return tradingAIRouterConfigResponse{
		Config:   cfg,
		Catalog:  tradingx.AIRouterCatalog(),
		Presets:  tradingx.AIRouterPresets(),
		Roles:    tradingx.AIRouterRoles(),
		Statuses: router.Statuses(ctx),
		Events:   events,
		Legacy:   legacy,
	}, nil
}

// serveTradingAIRouterConfigGet writes the router configuration payload. Shared by the session-gated
// public route and the token-gated internal bridge.
func (f *Features) serveTradingAIRouterConfigGet(w http.ResponseWriter, r *http.Request) {
	resp, err := f.buildTradingAIRouterResponse(r.Context(), f.tradingAIRouter())
	if err != nil {
		problem.Write(w, r, http.StatusInternalServerError, "internal", "Failed to load Trading AI router configuration")
		return
	}
	writeJSON(w, http.StatusOK, resp)
}

// serveTradingAIRouterConfigPut validates and saves a router configuration. actor labels the audit entry;
// an empty actor falls back to the authenticated session principal.
func (f *Features) serveTradingAIRouterConfigPut(w http.ResponseWriter, r *http.Request, actor string) {
	ctx := r.Context()
	router := f.tradingAIRouter()
	var in tradingAIRouterPutRequest
	// An empty body is allowed: nothing selected means the default (legacy) router configuration.
	if err := json.NewDecoder(io.LimitReader(r.Body, 64<<10)).Decode(&in); err != nil && !errors.Is(err, io.EOF) {
		problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
		return
	}
	if strings.TrimSpace(in.Preset) == "" && len(in.Roles) == 0 {
		in.UseLegacy = true
	}
	current, err := router.Config(ctx)
	if err != nil {
		problem.Write(w, r, http.StatusInternalServerError, "internal", "Failed to load Trading AI router configuration")
		return
	}
	if in.Revision > 0 && current.Configured && in.Revision != current.Revision {
		problem.Write(w, r, http.StatusConflict, "conflict", "Router configuration was changed elsewhere; reload and retry")
		return
	}
	if in.UseLegacy {
		if err := router.ClearConfig(ctx); err != nil {
			problem.Write(w, r, http.StatusInternalServerError, "internal", "Failed to reset Trading AI router configuration")
			return
		}
	} else {
		next, err := resolveRouterPut(in, current)
		if err != nil {
			problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, err.Error())
			return
		}
		legacy, err := tradingx.LoadAIConfig(ctx, f.St.DB)
		if err != nil {
			problem.Write(w, r, http.StatusInternalServerError, "internal", "Failed to load Trading AI configuration")
			return
		}
		for id, rr := range next.Roles {
			if rr.Transport == tradingx.RouterTransportCLI && legacy.CLIHostID == "" {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, fmt.Sprintf("%s: CLI transport needs an SSH host in the Trading AI configuration", id))
				return
			}
		}
		// Send custom models to Hermes with their provider (and profile): the catalog fills what the
		// user picked or typed as "provider/model".
		f.resolveRouterSlots(ctx, &next, legacy.HermesProfileID)
		if checked, err := tradingx.ValidateRouterConfig(next); err == nil {
			next = checked
		}
		if _, err := router.SaveConfig(ctx, next); err != nil {
			problem.Write(w, r, http.StatusInternalServerError, "internal", "Failed to save Trading AI router configuration")
			return
		}
	}
	resp, err := f.buildTradingAIRouterResponse(ctx, router)
	if err != nil {
		problem.Write(w, r, http.StatusInternalServerError, "internal", "Failed to load Trading AI router configuration")
		return
	}
	f.recordActor(ctx, actor, "trading.ai.router.update", "success", map[string]string{
		"preset":   resp.Config.Preset,
		"revision": fmt.Sprint(resp.Config.Revision),
	})
	writeJSON(w, http.StatusOK, resp)
}

// TradingAIRouterHandler serves /v1/trading/ai-router/* (session-gated multi-role model router).
func (f *Features) TradingAIRouterHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rest := strings.TrimPrefix(r.URL.Path, "/v1/trading/ai-router/")
		ctx := r.Context()
		router := f.tradingAIRouter()

		switch {
		case rest == "config" && r.Method == http.MethodGet:
			f.serveTradingAIRouterConfigGet(w, r)

		case rest == "config" && r.Method == http.MethodPut:
			f.serveTradingAIRouterConfigPut(w, r, "")

		case rest == "test" && r.Method == http.MethodPost:
			var in struct {
				Role string `json:"role"`
				Slot string `json:"slot"`
			}
			raw, _ := io.ReadAll(io.LimitReader(r.Body, 4<<10))
			if len(strings.TrimSpace(string(raw))) > 0 && json.Unmarshal(raw, &in) != nil {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
				return
			}
			role, err := tradingx.NormalizeRouterRole(in.Role)
			if err != nil {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, err.Error())
				return
			}
			switch in.Slot {
			case "", "primary", "fallback1", "fallback2":
			default:
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Unknown slot")
				return
			}
			writeJSON(w, http.StatusOK, f.testTradingAIRouterRole(ctx, router, role, in.Slot))

		case rest == "validate-model" && r.Method == http.MethodPost:
			f.serveTradingValidateModel(w, r)

		case rest == "hermes-models" && r.Method == http.MethodGet:
			f.serveTradingHermesModels(w, r)

		case rest == "reset-quota" && r.Method == http.MethodPost:
			var in struct {
				Model string `json:"model"`
			}
			raw, _ := io.ReadAll(io.LimitReader(r.Body, 4<<10))
			if len(strings.TrimSpace(string(raw))) > 0 && json.Unmarshal(raw, &in) != nil {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
				return
			}
			n := router.ResetQuota(ctx, in.Model)
			f.record(ctx, "trading.ai.router.reset_quota", "success", map[string]string{"model": in.Model})
			writeJSON(w, http.StatusOK, map[string]any{"ok": true, "reset": n, "statuses": router.Statuses(ctx)})

		default:
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		}
	})
}

// resolveRouterPut turns a PUT body ({preset} or full {roles}) into a validated config.
func resolveRouterPut(in tradingAIRouterPutRequest, current tradingx.AIRouterConfig) (tradingx.AIRouterConfig, error) {
	preset := strings.TrimSpace(in.Preset)
	if len(in.Roles) == 0 {
		if preset == "" || preset == tradingx.PresetCustom {
			return tradingx.AIRouterConfig{}, fmt.Errorf("%w: provide a preset or roles", tradingx.ErrInvalidRouterConfig)
		}
		return tradingx.RouterConfigFromPreset(preset)
	}
	// Optional fields: roles that are left out, and an empty primaryModel / zero timeoutSeconds inside a
	// role, keep the current (or default) value. Values that are sent are still validated strictly.
	roles := make(map[string]tradingx.AIRoleRoute, len(current.Roles)+len(in.Roles))
	for id, rr := range current.Roles {
		roles[id] = rr
	}
	for id, rr := range in.Roles {
		cur, has := current.Roles[id]
		if has {
			if strings.TrimSpace(rr.PrimaryModel) == "" {
				rr.PrimaryModel, rr.PrimaryEffort = cur.PrimaryModel, cur.PrimaryEffort
				if rr.CustomModelID == "" {
					rr.CustomModelID = cur.CustomModelID
				}
			}
			if rr.TimeoutSeconds == 0 {
				rr.TimeoutSeconds = cur.TimeoutSeconds
			}
		}
		roles[id] = rr
	}
	cfg, err := tradingx.ValidateRouterConfig(tradingx.AIRouterConfig{Preset: tradingx.PresetCustom, Roles: roles})
	if err != nil {
		return tradingx.AIRouterConfig{}, err
	}
	if preset != "" && preset != tradingx.PresetCustom {
		if p, err := tradingx.RouterConfigFromPreset(preset); err == nil && reflect.DeepEqual(p.Roles, cfg.Roles) {
			cfg.Preset = preset
		}
	}
	return cfg, nil
}

func (f *Features) testTradingAIRouterRole(ctx context.Context, router *tradingx.AIRouter, role, slot string) tradingAIRouterTestResponse {
	out := tradingAIRouterTestResponse{Role: role, Slot: slot, Attempts: []tradingx.AIRouterAttempt{}}
	started := time.Now()
	finish := func() tradingAIRouterTestResponse {
		if out.LatencyMs <= 0 {
			out.LatencyMs = time.Since(started).Milliseconds()
		}
		return out
	}
	cfg, err := tradingx.LoadAIConfig(ctx, f.St.DB)
	if err != nil {
		out.Detail, out.Error, out.ErrorKind = "Failed to load Trading AI configuration", "load ai config failed", tradingx.ErrKindError
		return finish()
	}
	pre := f.precheckTradingAIRoute(ctx, router, role, cfg)
	out.Transport = pre.transport
	switch pre.status {
	case 0:
	case http.StatusNoContent:
		out.Detail = "No Hermes profile found. Create one in Hermes settings first."
		out.Error, out.ErrorKind = out.Detail, tradingx.ErrKindConfig
		return finish()
	default:
		out.Detail = pre.detail
		out.Error, out.ErrorKind = pre.detail, tradingx.ErrKindConfig
		return finish()
	}
	// A minimal real call: one short prompt, no tools, no trading state touched.
	res, err := router.Invoke(ctx, role, tradingx.AIRouterRequest{
		Base:         cfg,
		SystemPrompt: "Ini adalah tes koneksi Router AI. Jawab singkat.",
		UserPayload:  "Balas OK",
		OnlySlot:     slot,
		IgnorePause:  true,
	})
	if err != nil {
		var all *tradingx.AllModelsFailedError
		if errors.As(err, &all) {
			out.Attempts = all.Attempts
			var total int64
			for _, a := range all.Attempts {
				total += a.LatencyMs
			}
			out.LatencyMs = total
			if last := lastFailedAttempt(all.Attempts); last != nil {
				out.Error, out.ErrorKind = last.Error, last.ErrorKind
				out.Provider, out.ProfileID = last.Provider, last.ProfileID
				out.Model, out.ModelLabel, out.Effort = last.Model, last.Label, last.Effort
			}
		} else {
			out.Error, out.ErrorKind = err.Error(), tradingx.ClassifyErrorKind(err, false)
		}
		out.Detail = err.Error()
		out.Probe = f.probeRouterTarget(ctx, cfg, out.ProfileID, out.Provider, out.Model)
		return finish()
	}
	reply := res.Content
	if len(reply) > 200 {
		reply = reply[:200]
	}
	out.OK = true
	out.Model, out.ModelLabel, out.ModelName = res.Model, res.ModelLabel, res.ModelName
	out.Effort, out.LatencyMs, out.FallbackUsed, out.Attempts = res.Effort, res.LatencyMs, res.FallbackUsed, res.Attempts
	out.Provider, out.ProfileID, out.Profile = res.Provider, res.ProfileID, res.ProfileName
	out.Reply = reply
	out.Detail = fmt.Sprintf("%s menjawab dalam %d ms", res.ProviderLabel, res.LatencyMs)
	return finish()
}

func lastFailedAttempt(attempts []tradingx.AIRouterAttempt) *tradingx.AIRouterAttempt {
	for i := len(attempts) - 1; i >= 0; i-- {
		if attempts[i].Outcome == tradingx.AttemptFailed {
			return &attempts[i]
		}
	}
	return nil
}
