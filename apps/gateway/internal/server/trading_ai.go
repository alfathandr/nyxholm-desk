package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/fxrate"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

type tradingAIHermesProfileSummary struct {
	ID               string   `json:"id"`
	Name             string   `json:"name"`
	Slug             string   `json:"slug"`
	Description      string   `json:"description"`
	Color            string   `json:"color"`
	DefaultModel     string   `json:"defaultModel"`
	IsDefault        bool     `json:"isDefault"`
	Modules          []string `json:"modules"`
	HasTradingAccess bool     `json:"hasTradingAccess"`
}

type tradingAISSHHostSummary struct {
	HostID  string `json:"hostId"`
	Label   string `json:"label"`
	Address string `json:"address"`
	State   string `json:"state"`
}

type tradingAIConfigResponse struct {
	Config         tradingx.AIConfig               `json:"config"`
	ActiveSummary  string                          `json:"activeSummary"`
	Ready          bool                            `json:"ready"`
	HermesProfiles []tradingAIHermesProfileSummary `json:"hermesProfiles"`
	SSHHosts       []tradingAISSHHostSummary       `json:"sshHosts"`
	CLIPresets     []tradingx.CLIPreset            `json:"cliPresets"`
}

type tradingAITestResponse struct {
	OK           bool                   `json:"ok"`
	Mode         string                 `json:"mode"`
	LatencyMs    int64                  `json:"latencyMs"`
	Model        string                 `json:"model,omitempty"`
	Detail       string                 `json:"detail"`
	DetectedCLIs []tradingx.DetectedCLI `json:"detectedClis,omitempty"`
}

type internalAIChatRequest struct {
	SystemPrompt string               `json:"systemPrompt"`
	Messages     []tradingx.AIMessage `json:"messages"`
}

type internalAIAdviseRequest struct {
	SystemPrompt string `json:"systemPrompt"`
	UserPayload  string `json:"userPayload"`
	TaskRole     string `json:"taskRole,omitempty"` // router role; "" = fast_scanner_and_guard
}

type internalAIAdviseResponse struct {
	OK            bool                       `json:"ok"`
	Mode          string                     `json:"mode"`
	EngineType    string                     `json:"engineType"`
	ModelName     string                     `json:"modelName"`
	ProviderLabel string                     `json:"providerLabel"`
	LatencyMs     int64                      `json:"latencyMs"`
	Content       string                     `json:"content"`
	Usage         json.RawMessage            `json:"usage,omitempty"`
	Role          string                     `json:"role"`
	RouterModel   string                     `json:"routerModel"`
	Effort        string                     `json:"effort"`
	FallbackUsed  bool                       `json:"fallbackUsed"`
	Attempts      []tradingx.AIRouterAttempt `json:"attempts"`
}

// internalAIAdviseFailure is returned (HTTP 502) when every model of the role chain failed;
// the engine must hold state (no new positions).
type internalAIAdviseFailure struct {
	OK        bool                       `json:"ok"`
	Error     string                     `json:"error"`
	HoldState bool                       `json:"holdState"`
	Role      string                     `json:"role"`
	Detail    string                     `json:"detail"`
	Attempts  []tradingx.AIRouterAttempt `json:"attempts"`
}

func (f *Features) resolveTradingHermesProfile(ctx context.Context, profileID string) (hermesx.Profile, bool) {
	if f.Hermes == nil {
		return hermesx.Profile{}, false
	}
	if pid := strings.TrimSpace(profileID); pid != "" {
		if p, err := f.Hermes.Get(ctx, pid); err == nil {
			return p, true
		}
		return hermesx.Profile{}, false
	}
	profiles, err := f.Hermes.List(ctx)
	if err != nil || len(profiles) == 0 {
		return hermesx.Profile{}, false
	}
	// Prefer default profile if it has Trading access, then any profile with Trading access, then default.
	for _, p := range profiles {
		if p.IsDefault && hermesx.HasModule(p.Modules, hermesx.ModuleTrading) {
			return p, true
		}
	}
	for _, p := range profiles {
		if hermesx.HasModule(p.Modules, hermesx.ModuleTrading) {
			return p, true
		}
	}
	for _, p := range profiles {
		if p.IsDefault {
			return p, true
		}
	}
	return profiles[0], true
}

func (f *Features) buildTradingAIConfigResponse(ctx context.Context, cfg tradingx.AIConfig) tradingAIConfigResponse {
	profiles := make([]tradingAIHermesProfileSummary, 0)
	if f.Hermes != nil {
		if list, err := f.Hermes.List(ctx); err == nil {
			for _, p := range list {
				mods := p.Modules
				if mods == nil {
					mods = []string{}
				}
				profiles = append(profiles, tradingAIHermesProfileSummary{
					ID:               p.ID,
					Name:             p.Name,
					Slug:             p.Slug,
					Description:      p.Description,
					Color:            p.Color,
					DefaultModel:     p.DefaultModel,
					IsDefault:        p.IsDefault,
					Modules:          mods,
					HasTradingAccess: hermesx.HasModule(p.Modules, hermesx.ModuleTrading),
				})
			}
		}
	}

	hosts := make([]tradingAISSHHostSummary, 0)
	if f.Mon != nil {
		if list, err := f.Mon.List(ctx); err == nil {
			for _, h := range list {
				label := h.Label
				if label == "" {
					label = h.Address
				}
				hosts = append(hosts, tradingAISSHHostSummary{
					HostID:  h.HostID,
					Label:   label,
					Address: h.Address,
					State:   h.State,
				})
			}
		}
	}

	ready := false
	summary := "Not configured"
	switch cfg.Mode {
	case tradingx.AIModeCLI:
		hostLabel := cfg.CLIHostID
		for _, h := range hosts {
			if h.HostID == cfg.CLIHostID {
				hostLabel = h.Label
				ready = true
				break
			}
		}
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
		if cfg.CLIModel != "" {
			toolLabel = fmt.Sprintf("%s (%s)", toolLabel, cfg.CLIModel)
		}
		if ready {
			summary = fmt.Sprintf("CLI: %s @ %s", toolLabel, hostLabel)
		} else {
			summary = fmt.Sprintf("CLI: %s (select SSH host)", toolLabel)
		}
	default:
		if prof, ok := f.resolveTradingHermesProfile(ctx, cfg.HermesProfileID); ok {
			if !hermesx.HasModule(prof.Modules, hermesx.ModuleTrading) {
				ready = false
				summary = fmt.Sprintf("Hermes: %s (Trading module off)", prof.Name)
			} else {
				ready = true
				model := cfg.HermesModel
				if model == "" {
					model = prof.DefaultModel
				}
				if rc, err := f.tradingAIRouter().Config(ctx); err == nil && rc.Configured {
					// An active router preset decides the model per role. The legacy
					// hermesProvider/hermesModel block is not the active model, so it is not shown.
					label := rc.Preset
					if p, ok := tradingx.LookupRouterPreset(rc.Preset); ok {
						label = p.Label
					} else if rc.Preset == tradingx.PresetCustom {
						label = "Custom"
					}
					summary = fmt.Sprintf("Router AI: %s (%s)", label, prof.Name)
				} else if model != "" {
					summary = fmt.Sprintf("Hermes: %s (%s)", prof.Name, model)
				} else {
					summary = fmt.Sprintf("Hermes: %s", prof.Name)
				}
			}
		} else {
			summary = "Hermes (no profile selected)"
		}
	}

	return tradingAIConfigResponse{
		Config:         cfg,
		ActiveSummary:  summary,
		Ready:          ready,
		HermesProfiles: profiles,
		SSHHosts:       hosts,
		CLIPresets:     tradingx.CLIPresets(),
	}
}

// TradingAIHandler serves /v1/trading/ai/* (authenticated browser endpoints for configuring
// and testing Hermes Profile vs SSH Subscription CLI modes).
func (f *Features) TradingAIHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rest := strings.TrimPrefix(r.URL.Path, "/v1/trading/ai/")
		ctx := r.Context()

		switch {
		case rest == "config" && r.Method == http.MethodGet:
			cfg, err := tradingx.LoadAIConfig(ctx, f.St.DB)
			if err != nil {
				problem.Write(w, r, http.StatusInternalServerError, "internal", "Failed to load Trading AI configuration")
				return
			}
			writeJSON(w, http.StatusOK, f.buildTradingAIConfigResponse(ctx, cfg))

		case rest == "config" && r.Method == http.MethodPut:
			var in tradingx.AIConfig
			dec := json.NewDecoder(io.LimitReader(r.Body, 32<<10))
			dec.DisallowUnknownFields()
			if err := dec.Decode(&in); err != nil {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
				return
			}
			validated, err := tradingx.ValidateAIConfig(in)
			if err != nil {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, err.Error())
				return
			}
			if validated.Mode == tradingx.AIModeHermes && validated.HermesProfileID != "" {
				if _, ok := f.resolveTradingHermesProfile(ctx, validated.HermesProfileID); !ok {
					problem.Write(w, r, http.StatusBadRequest, problem.CodeNotFound, "Selected Hermes profile not found")
					return
				}
			}
			if validated.Mode == tradingx.AIModeCLI {
				if f.Mon == nil {
					problem.Write(w, r, http.StatusServiceUnavailable, "ssh_monitor_unavailable", "SSH host registry is not available")
					return
				}
				if _, ok := f.Mon.Hops(validated.CLIHostID); !ok {
					problem.Write(w, r, http.StatusBadRequest, problem.CodeNotFound, "Selected SSH server is not registered in Monitoring")
					return
				}
			}
			saved, err := tradingx.SaveAIConfig(ctx, f.St.DB, validated)
			if err != nil {
				problem.Write(w, r, http.StatusInternalServerError, "internal", "Failed to save Trading AI configuration")
				return
			}
			f.record(ctx, "trading.ai.config.update", "success", map[string]string{
				"mode":            saved.Mode,
				"hermesProfileId": saved.HermesProfileID,
				"cliHostId":       saved.CLIHostID,
				"cliTool":         saved.CLITool,
			})
			writeJSON(w, http.StatusOK, f.buildTradingAIConfigResponse(ctx, saved))

		case rest == "test" && r.Method == http.MethodPost:
			var in tradingx.AIConfig
			raw, _ := io.ReadAll(io.LimitReader(r.Body, 32<<10))
			if len(strings.TrimSpace(string(raw))) > 0 {
				if err := json.Unmarshal(raw, &in); err != nil {
					problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
					return
				}
			} else {
				loaded, err := tradingx.LoadAIConfig(ctx, f.St.DB)
				if err != nil {
					problem.Write(w, r, http.StatusInternalServerError, "internal", "Failed to load Trading AI configuration")
					return
				}
				in = loaded
			}
			cfg, err := tradingx.ValidateAIConfig(in)
			if err != nil {
				writeJSON(w, http.StatusOK, tradingAITestResponse{
					OK:     false,
					Mode:   in.Mode,
					Detail: err.Error(),
				})
				return
			}
			res := f.testTradingAIConfig(ctx, cfg)
			writeJSON(w, http.StatusOK, res)

		default:
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		}
	})
}

func (f *Features) testTradingAIConfig(ctx context.Context, cfg tradingx.AIConfig) tradingAITestResponse {
	start := time.Now()
	if cfg.Mode == tradingx.AIModeCLI {
		if f.Mon == nil || f.SSH == nil {
			return tradingAITestResponse{
				OK:     false,
				Mode:   tradingx.AIModeCLI,
				Detail: "SSH manager or server registry is not configured on gateway",
			}
		}
		hops, ok := f.Mon.Hops(cfg.CLIHostID)
		if !ok {
			return tradingAITestResponse{
				OK:     false,
				Mode:   tradingx.AIModeCLI,
				Detail: "Selected SSH server is not registered in Monitoring",
			}
		}
		probeCmd := tradingx.BuildCLIProbeCommand(cfg.CLIBinary)
		execRes := f.SSH.Exec(ctx, hops, probeCmd, "", 20*time.Second)
		lat := time.Since(start).Milliseconds()
		if execRes.Error != "" {
			return tradingAITestResponse{
				OK:        false,
				Mode:      tradingx.AIModeCLI,
				LatencyMs: lat,
				Detail:    fmt.Sprintf("SSH connection failed (%s)", execRes.Error),
			}
		}
		detected := tradingx.ParseCLIProbeOutput(execRes.Output)
		targetFound := false
		targetBin := cfg.CLIBinary
		if targetBin == "" {
			switch cfg.CLITool {
			case tradingx.CLIToolAntigravity:
				targetBin = "agy"
			case tradingx.CLIToolClaude:
				targetBin = "claude"
			case tradingx.CLIToolCodex:
				targetBin = "codex"
			}
		}
		var foundBin, targetVer string
		for _, d := range detected {
			if !d.Found {
				continue
			}
			matched := false
			if cfg.CLIBinary != "" {
				matched = d.Binary == targetBin || d.Path == targetBin
			} else {
				matched = d.Tool == cfg.CLITool || (targetBin != "" && d.Binary == targetBin)
			}
			if matched {
				targetFound = true
				foundBin = d.Binary
				targetVer = d.Version
				break
			}
		}
		if !targetFound {
			return tradingAITestResponse{
				OK:           false,
				Mode:         tradingx.AIModeCLI,
				LatencyMs:    lat,
				Detail:       fmt.Sprintf("SSH OK, but CLI binary %q was not found in PATH on server", targetBin),
				DetectedCLIs: detected,
			}
		}
		if foundBin == "" {
			foundBin = targetBin
		}
		detail := fmt.Sprintf("SSH connected and %q is ready", foundBin)
		if targetVer != "" {
			detail = fmt.Sprintf("SSH connected: %s (%s)", foundBin, targetVer)
		}
		return tradingAITestResponse{
			OK:           true,
			Mode:         tradingx.AIModeCLI,
			LatencyMs:    lat,
			Model:        cfg.CLIModel,
			Detail:       detail,
			DetectedCLIs: detected,
		}
	}

	// Hermes profile probe
	prof, ok := f.resolveTradingHermesProfile(ctx, cfg.HermesProfileID)
	if !ok {
		return tradingAITestResponse{
			OK:     false,
			Mode:   tradingx.AIModeHermes,
			Detail: "No Hermes profile found. Create one in Hermes settings first.",
		}
	}
	if !hermesx.HasModule(prof.Modules, hermesx.ModuleTrading) {
		return tradingAITestResponse{
			OK:     false,
			Mode:   tradingx.AIModeHermes,
			Detail: fmt.Sprintf("Profile %q does not have the Trading module enabled. Enable the Trading module on this Hermes profile first.", prof.Name),
		}
	}
	res, testErr := f.Hermes.Test(ctx, prof.ID)
	lat := time.Since(start).Milliseconds()
	if testErr != nil || !res.OK {
		msg := res.Error
		if msg == "" && testErr != nil {
			msg = testErr.Error()
		}
		if msg == "" {
			msg = "Hermes profile unreachable"
		}
		return tradingAITestResponse{
			OK:        false,
			Mode:      tradingx.AIModeHermes,
			LatencyMs: lat,
			Detail:    fmt.Sprintf("Profile %q failed: %s", prof.Name, msg),
		}
	}
	model := cfg.HermesModel
	if model == "" {
		model = res.Model
	}
	if model == "" {
		model = prof.DefaultModel
	}
	return tradingAITestResponse{
		OK:        true,
		Mode:      tradingx.AIModeHermes,
		LatencyMs: lat,
		Model:     model,
		Detail:    fmt.Sprintf("Connected to Hermes profile %q", prof.Name),
	}
}

// TradingInternalAIHandler serves backend-only POST /internal/trading/* requests from
// apps/trading-engine over the peer-verified gateway:8091 listener.
func (f *Features) TradingInternalAIHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx := r.Context()
		switch r.URL.Path {
		case "/internal/trading/ai/chat/stream":
			f.handleInternalTradingChatStream(ctx, w, r)
		case "/internal/trading/ai/advise":
			f.handleInternalTradingAdvise(ctx, w, r)
		case "/internal/trading/notifications/event":
			f.handleInternalTradingNotificationEvent(ctx, w, r)
		case "/internal/trading/ai-router/config":
			f.handleInternalTradingAIRouterConfig(w, r)
		case "/internal/trading/fx":
			f.handleInternalTradingFX(w, r)
		default:
			if r.URL.Path == "/internal/trading/events" || strings.HasPrefix(r.URL.Path, "/internal/trading/events/") {
				f.handleInternalTradingEventsRead(w, r)
				return
			}
			if strings.HasPrefix(r.URL.Path, "/internal/trading/accounts/") {
				f.handleInternalTradingAccountCredentials(ctx, w, r)
				return
			}
			http.NotFound(w, r)
		}
	})
}

// internalRouterPutScope is the only MCP scope allowed to change the Trading AI router configuration.
const internalRouterPutScope = "read_backtest_proposals"

// handleInternalTradingAIRouterConfig serves GET and PUT /internal/trading/ai-router/config to the engine.
// PUT requires the X-Nyx-Mcp-Scope header set by the gateway MCP path and is audited as actor "mcp".
func (f *Features) handleInternalTradingAIRouterConfig(w http.ResponseWriter, r *http.Request) {
	switch r.Method {
	case http.MethodGet:
		f.serveTradingAIRouterConfigGet(w, r)
	case http.MethodPut:
		if r.Header.Get("X-Nyx-Mcp-Scope") != internalRouterPutScope {
			http.Error(w, "forbidden", http.StatusForbidden)
			return
		}
		f.serveTradingAIRouterConfigPut(w, r, "mcp")
	default:
		w.Header().Set("Allow", "GET, PUT")
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
	}
}

// handleInternalTradingFX serves GET /internal/trading/fx with the same payload as GET /v1/trading/fx.
func (f *Features) handleInternalTradingFX(w http.ResponseWriter, r *http.Request) {
	svc, ok := f.TradingFX.(*fxrate.Service)
	if !ok || svc == nil {
		problem.Write(w, r, http.StatusServiceUnavailable, "fx_unavailable", "Kurs belum tersedia")
		return
	}
	svc.Handler().ServeHTTP(w, r)
}

func (f *Features) handleInternalTradingChatStream(ctx context.Context, w http.ResponseWriter, r *http.Request) {
	var req internalAIChatRequest
	if err := json.NewDecoder(io.LimitReader(r.Body, 2<<20)).Decode(&req); err != nil {
		http.Error(w, "invalid json", http.StatusBadRequest)
		return
	}
	cfg, err := tradingx.LoadAIConfig(ctx, f.St.DB)
	if err != nil {
		http.Error(w, "failed to load ai config", http.StatusInternalServerError)
		return
	}

	writeSSE := func(rc *http.ResponseController, delta string) {
		if delta == "" {
			return
		}
		b, _ := json.Marshal(map[string]string{"delta": delta})
		_, _ = fmt.Fprintf(w, "data: %s\n\n", b)
		_ = rc.Flush()
	}

	if cfg.Mode == tradingx.AIModeCLI {
		if f.Mon == nil || f.SSH == nil {
			http.Error(w, "ssh backend unavailable", http.StatusServiceUnavailable)
			return
		}
		hops, ok := f.Mon.Hops(cfg.CLIHostID)
		if !ok {
			http.Error(w, "selected ssh host not found", http.StatusBadRequest)
			return
		}
		cmd, err := tradingx.BuildCLICommand(cfg)
		if err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		stdinPrompt := tradingx.BuildCLIPrompt(req.SystemPrompt, req.Messages)

		rc := http.NewResponseController(w)
		_ = rc.SetWriteDeadline(time.Time{})
		w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-Accel-Buffering", "no")
		w.WriteHeader(http.StatusOK)
		_ = rc.Flush()

		res := f.SSH.ExecStream(ctx, hops, cmd, stdinPrompt, 3*time.Minute, func(chunk string) {
			clean := tradingx.StripANSI(chunk)
			if clean != "" {
				writeSSE(rc, clean)
			}
		})
		if res.Error != "" {
			writeSSE(rc, fmt.Sprintf("\n\n[SSH CLI error: %s]", res.Error))
		} else if res.ExitCode != 0 {
			writeSSE(rc, fmt.Sprintf("\n\n[CLI exited with code %d]", res.ExitCode))
		}
		_, _ = fmt.Fprint(w, "data: [DONE]\n\n")
		_ = rc.Flush()
		return
	}

	// Hermes profile mode
	prof, ok := f.resolveTradingHermesProfile(ctx, cfg.HermesProfileID)
	if !ok {
		// Signal trading-engine to fall back to env HERMES_* or local telemetry summary.
		w.WriteHeader(http.StatusNoContent)
		return
	}
	if !hermesx.HasModule(prof.Modules, hermesx.ModuleTrading) {
		http.Error(w, fmt.Sprintf("Profil Hermes %q belum memiliki izin modul Trading. Aktifkan modul Trading pada profil Hermes tersebut terlebih dahulu.", prof.Name), http.StatusForbidden)
		return
	}

	rawMsgs := make([]json.RawMessage, 0, len(req.Messages))
	for _, m := range req.Messages {
		role := m.Role
		if role != "user" && role != "assistant" {
			continue
		}
		b, _ := json.Marshal(map[string]string{"role": role, "content": m.Content})
		rawMsgs = append(rawMsgs, b)
	}
	if len(rawMsgs) == 0 {
		http.Error(w, "empty messages", http.StatusBadRequest)
		return
	}

	sysPrompt := req.SystemPrompt
	if ps := strings.TrimSpace(prof.SystemPrompt); ps != "" {
		sysPrompt = ps + "\n\n--- NYXHOLM TRADING ENGINE AUTHORITATIVE MANDATE & RUNTIME PROTOCOL (TAKES PRECEDENCE) ---\n" + req.SystemPrompt
	}
	disableArtifacts := false
	chatReq := hermesx.ChatStreamRequest{
		Model:             cfg.HermesModel,
		Provider:          cfg.HermesProvider,
		System:            sysPrompt,
		EnableArtifacts:   &disableArtifacts,
		SkipModuleContext: true,
		Messages:          rawMsgs,
	}

	rc := http.NewResponseController(w)
	_ = rc.SetWriteDeadline(time.Time{})
	w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Accel-Buffering", "no")
	w.WriteHeader(http.StatusOK)
	_ = rc.Flush()

	if err := f.Hermes.StreamTextDeltas(ctx, prof.ID, chatReq, func(delta string) {
		writeSSE(rc, delta)
	}); err != nil {
		writeSSE(rc, fmt.Sprintf("\n\n[Hermes profile %q error: %v]", prof.Name, err))
	}
	_, _ = fmt.Fprint(w, "data: [DONE]\n\n")
	_ = rc.Flush()
}

func (f *Features) handleInternalTradingAdvise(ctx context.Context, w http.ResponseWriter, r *http.Request) {
	var req internalAIAdviseRequest
	if err := json.NewDecoder(io.LimitReader(r.Body, 2<<20)).Decode(&req); err != nil {
		http.Error(w, "invalid json", http.StatusBadRequest)
		return
	}
	role, err := tradingx.NormalizeRouterRole(req.TaskRole)
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadRequest)
		return
	}
	cfg, err := tradingx.LoadAIConfig(ctx, f.St.DB)
	if err != nil {
		http.Error(w, "failed to load ai config", http.StatusInternalServerError)
		return
	}
	router := f.tradingAIRouter()
	pre := f.precheckTradingAIRoute(ctx, router, role, cfg)
	w.Header().Set("X-Trading-AI-Engine", pre.transport)
	w.Header().Set("X-Trading-AI-Model", pre.primaryModel)
	w.Header().Set("X-Trading-AI-Role", role)
	if pre.status == http.StatusNoContent {
		// Signal trading-engine to fall back to env HERMES_* or local telemetry summary.
		w.WriteHeader(http.StatusNoContent)
		return
	}
	if pre.status != 0 {
		http.Error(w, pre.detail, pre.status)
		return
	}

	res, err := router.Invoke(ctx, role, tradingx.AIRouterRequest{Base: cfg, SystemPrompt: req.SystemPrompt, UserPayload: req.UserPayload})
	if err != nil {
		var all *tradingx.AllModelsFailedError
		if errors.As(err, &all) {
			w.Header().Set("X-Trading-AI-Hold", "1")
			writeJSON(w, http.StatusBadGateway, internalAIAdviseFailure{
				OK: false, Error: "all_models_failed", HoldState: true, Role: role,
				Detail: err.Error(), Attempts: all.Attempts,
			})
			return
		}
		http.Error(w, "ai router failed: "+err.Error(), http.StatusBadGateway)
		return
	}
	w.Header().Set("X-Trading-AI-Engine", res.EngineType)
	w.Header().Set("X-Trading-AI-Model", res.ModelName)
	writeJSON(w, http.StatusOK, internalAIAdviseResponse{
		OK:            true,
		Mode:          res.EngineType,
		EngineType:    res.EngineType,
		ModelName:     res.ModelName,
		ProviderLabel: res.ProviderLabel,
		LatencyMs:     res.LatencyMs,
		Content:       strings.TrimSpace(res.Content),
		Usage:         res.Usage,
		Role:          res.Role,
		RouterModel:   res.Model,
		Effort:        res.Effort,
		FallbackUsed:  res.FallbackUsed,
		Attempts:      res.Attempts,
	})
}
