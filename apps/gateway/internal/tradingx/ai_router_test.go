package tradingx

import (
	"context"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

type fakeRouterRuntime struct {
	mu    sync.Mutex
	calls []AIRouterCall
	fn    func(ctx context.Context, call AIRouterCall) (AIRouterRuntimeResult, error)
}

func (f *fakeRouterRuntime) Call(ctx context.Context, call AIRouterCall) (AIRouterRuntimeResult, error) {
	f.mu.Lock()
	f.calls = append(f.calls, call)
	f.mu.Unlock()
	if f.fn != nil {
		return f.fn(ctx, call)
	}
	return AIRouterRuntimeResult{Content: "OK", EngineType: call.Transport, ModelName: call.Model}, nil
}

func (f *fakeRouterRuntime) models() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := make([]string, len(f.calls))
	for i, c := range f.calls {
		out[i] = c.Model + "/" + c.Effort
	}
	return out
}

func failModels(errs map[string]error) func(context.Context, AIRouterCall) (AIRouterRuntimeResult, error) {
	return func(_ context.Context, call AIRouterCall) (AIRouterRuntimeResult, error) {
		if err, ok := errs[call.Model]; ok {
			return AIRouterRuntimeResult{}, err
		}
		return AIRouterRuntimeResult{Content: "OK", EngineType: call.Transport, ModelName: call.Model}, nil
	}
}

func newTestRouter(t *testing.T, rt AIRouterRuntime, preset string) (*AIRouter, *time.Time) {
	t.Helper()
	now := time.Date(2026, 12, 12, 8, 0, 0, 0, time.UTC)
	r := NewAIRouter(nil, rt)
	r.Now = func() time.Time { return now }
	if preset != "" {
		cfg, err := RouterConfigFromPreset(preset)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := r.SaveConfig(context.Background(), cfg); err != nil {
			t.Fatal(err)
		}
	}
	return r, &now
}

var cliBase = AIConfig{Mode: AIModeCLI, CLIHostID: "vps", CLITool: CLIToolAntigravity}

func TestRouterPresetContents(t *testing.T) {
	p, ok := LookupRouterPreset(PresetOptimalAntigravity)
	if !ok {
		t.Fatal("missing optimal preset")
	}
	want := map[string]AIRoleRoute{
		RoleFastScannerAndGuard:     route(ModelGemini4Hydrogen, "low", ModelGemini4Neon, "low", ModelGemini4Carbon, "low", 45),
		RoleSessionGameplanAndFlip:  route(ModelGemini4Neon, "high", ModelClaudeSonnet55Thinking, "thinking", ModelGemini4Carbon, "high", 90),
		RoleDeepAuditAndReeval:      route(ModelClaudeSonnet55Thinking, "thinking", ModelGemini4Neon, "xhigh", ModelGemini4Carbon, "high", 180),
		RoleDailyResearchJournal:    route(ModelClaudeSonnet55Thinking, "thinking", ModelGemini4Neon, "xhigh", ModelGemini4Carbon, "high", 240),
		RoleBacktradeReplayAgent:    route(ModelGemini4Hydrogen, "low", ModelGemini4Neon, "low", ModelGemini4Carbon, "low", 45),
		RoleWhatsAppMessageComposer: route(ModelGemini4Hydrogen, "low", "", "", "", "", 4),
	}
	if len(p.Roles) != 6 {
		t.Fatalf("expected 6 roles, got %d", len(p.Roles))
	}
	for id, w := range want {
		if p.Roles[id] != w {
			t.Fatalf("%s: got %+v want %+v", id, p.Roles[id], w)
		}
	}
	for _, id := range []string{PresetOptimalAntigravity, PresetSingleNeonAutoEffort, PresetFullHydrogen} {
		cfg, err := RouterConfigFromPreset(id)
		if err != nil {
			t.Fatalf("preset %s invalid: %v", id, err)
		}
		if !cfg.Configured || cfg.Preset != id {
			t.Fatalf("preset %s: %+v", id, cfg)
		}
	}
	neon, _ := LookupRouterPreset(PresetSingleNeonAutoEffort)
	for id, eff := range map[string]string{RoleFastScannerAndGuard: "low", RoleSessionGameplanAndFlip: "high", RoleDeepAuditAndReeval: "xhigh", RoleDailyResearchJournal: "xhigh", RoleBacktradeReplayAgent: "low", RoleWhatsAppMessageComposer: "low"} {
		rr := neon.Roles[id]
		if rr.PrimaryModel != ModelGemini4Neon || rr.PrimaryEffort != eff || rr.Fallback1Model != ModelGemini4Carbon {
			t.Fatalf("single neon %s: %+v", id, rr)
		}
	}
	hy, _ := LookupRouterPreset(PresetFullHydrogen)
	if rr := hy.Roles[RoleDeepAuditAndReeval]; rr.PrimaryModel != ModelGemini4Hydrogen || rr.PrimaryEffort != "xhigh" || rr.Fallback1Model != ModelGemini4Neon {
		t.Fatalf("full hydrogen deep audit: %+v", rr)
	}
	argon, _ := LookupRouterModel(ModelGemini4Argon)
	if !argon.Deprecated || argon.Badge != "Leaving Soon" || argon.MigrateTo != ModelGemini4Neon {
		t.Fatalf("argon catalog: %+v", argon)
	}
	cl, _ := LookupRouterModel(ModelClaudeSonnet55Thinking)
	if cl.QuotaFamily != QuotaFamilyPartnerClaude {
		t.Fatalf("claude family: %+v", cl)
	}
}

func TestRouterValidation(t *testing.T) {
	base, _ := LookupRouterPreset(PresetOptimalAntigravity)
	mutate := func(fn func(rr *AIRoleRoute)) AIRouterConfig {
		roles := map[string]AIRoleRoute{}
		for k, v := range base.Roles {
			roles[k] = v
		}
		rr := roles[RoleDeepAuditAndReeval]
		fn(&rr)
		roles[RoleDeepAuditAndReeval] = rr
		return AIRouterConfig{Roles: roles}
	}
	cases := map[string]AIRouterConfig{
		"carbon xhigh":    mutate(func(rr *AIRoleRoute) { rr.Fallback2Effort = "xhigh" }),
		"claude low":      mutate(func(rr *AIRoleRoute) { rr.PrimaryEffort = "low" }),
		"unknown model":   mutate(func(rr *AIRoleRoute) { rr.Fallback1Model = "gpt-9" }),
		"fb2 without fb1": mutate(func(rr *AIRoleRoute) { rr.Fallback1Model, rr.Fallback1Effort = "", "" }),
		"timeout zero":    mutate(func(rr *AIRoleRoute) { rr.TimeoutSeconds = 0 }),
		"bad transport":   mutate(func(rr *AIRoleRoute) { rr.Transport = "ssh" }),
		"bad custom id": mutate(func(rr *AIRoleRoute) {
			rr.PrimaryModel, rr.PrimaryEffort, rr.CustomModelID = ModelCustom, "default", "x;rm"
		}),
		"custom xhigh":      mutate(func(rr *AIRoleRoute) { rr.PrimaryModel, rr.PrimaryEffort = ModelCustom, "xhigh" }),
		"effort sans model": mutate(func(rr *AIRoleRoute) { rr.Fallback2Model = "" }),
	}
	for name, cfg := range cases {
		if _, err := ValidateRouterConfig(cfg); !errors.Is(err, ErrInvalidRouterConfig) {
			t.Fatalf("%s: expected ErrInvalidRouterConfig, got %v", name, err)
		}
	}
	missing := AIRouterConfig{Roles: map[string]AIRoleRoute{RoleFastScannerAndGuard: base.Roles[RoleFastScannerAndGuard]}}
	if _, err := ValidateRouterConfig(missing); !errors.Is(err, ErrInvalidRouterConfig) {
		t.Fatalf("missing roles must fail: %v", err)
	}
	ok := mutate(func(rr *AIRoleRoute) {
		rr.PrimaryModel, rr.PrimaryEffort, rr.CustomModelID = ModelCustom, "", "my-model"
	})
	cfg, err := ValidateRouterConfig(ok)
	if err != nil || cfg.Roles[RoleDeepAuditAndReeval].PrimaryEffort != EffortDefault {
		t.Fatalf("custom default effort: %+v %v", cfg.Roles[RoleDeepAuditAndReeval], err)
	}
	if _, err := RouterConfigFromPreset("nope"); !errors.Is(err, ErrInvalidRouterConfig) {
		t.Fatalf("unknown preset: %v", err)
	}
}

func TestRouterFallbackOn429PausesPrimaryAndSkipsIt(t *testing.T) {
	rt := &fakeRouterRuntime{fn: failModels(map[string]error{
		ModelGemini4Hydrogen: &AIRuntimeError{Status: 429, Message: "Too Many Requests"},
	})}
	r, now := newTestRouter(t, rt, PresetOptimalAntigravity)
	var hooked []AIRouterEvent
	r.AddHook(AIRouterHookFunc(func(_ context.Context, ev AIRouterEvent) { hooked = append(hooked, ev) }))
	ctx := context.Background()

	res, err := r.Invoke(ctx, "", AIRouterRequest{Base: cliBase, UserPayload: "{}"})
	if err != nil {
		t.Fatal(err)
	}
	if res.Role != RoleFastScannerAndGuard || res.Model != ModelGemini4Neon || res.Effort != "low" || !res.FallbackUsed || res.Transport != AIModeCLI {
		t.Fatalf("unexpected result: %+v", res)
	}
	if len(res.Attempts) != 2 || res.Attempts[0].Outcome != AttemptFailed || res.Attempts[0].Reason != RouterReasonQuota || res.Attempts[1].Outcome != AttemptOK {
		t.Fatalf("attempts: %+v", res.Attempts)
	}
	st := r.statusOf(ModelGemini4Hydrogen, *now)
	if st.Status != ModelStatusQuotaPaused || st.PausedUntil != now.Add(30*time.Minute).Unix() || st.FailuresTotal != 1 {
		t.Fatalf("hydrogen status: %+v", st)
	}
	want := "Router AI mengalihkan Fast Scanner & Guard dari Gemini 4 Hydrogen ke Gemini 4 Neon (low) karena batas kuota 5-jam tercapai."
	if len(hooked) != 1 || hooked[0].Message != want || r.Events()[0].Message != want {
		t.Fatalf("events: %+v", hooked)
	}

	// Next call skips the paused primary entirely.
	rt.calls = nil
	res, err = r.Invoke(ctx, RoleFastScannerAndGuard, AIRouterRequest{Base: cliBase})
	if err != nil {
		t.Fatal(err)
	}
	if got := rt.models(); len(got) != 1 || got[0] != "gemini-4-neon/low" {
		t.Fatalf("paused primary must be skipped, calls=%v", got)
	}
	if res.Attempts[0].Outcome != AttemptSkipped || res.Attempts[0].Model != ModelGemini4Hydrogen || !res.FallbackUsed {
		t.Fatalf("attempts: %+v", res.Attempts)
	}
	if len(r.Events()) != 2 || r.Events()[0].Reason != RouterReasonPaused {
		t.Fatalf("expected one skip notice, got %+v", r.Events())
	}
	// Skip notice is not repeated for the same pause window.
	_, _ = r.Invoke(ctx, RoleFastScannerAndGuard, AIRouterRequest{Base: cliBase})
	if len(r.Events()) != 2 {
		t.Fatalf("skip notice repeated: %+v", r.Events())
	}

	// After the pause expires the primary is retried.
	*now = now.Add(31 * time.Minute)
	rt.calls = nil
	rt.fn = nil
	res, err = r.Invoke(ctx, RoleFastScannerAndGuard, AIRouterRequest{Base: cliBase})
	if err != nil || res.Model != ModelGemini4Hydrogen || res.FallbackUsed {
		t.Fatalf("expected hydrogen after pause, got %+v %v", res, err)
	}

	// reset-quota clears a pause immediately.
	rt.fn = failModels(map[string]error{ModelGemini4Hydrogen: errors.New("You have reached the 5-hour limit for this model")})
	_, _ = r.Invoke(ctx, RoleFastScannerAndGuard, AIRouterRequest{Base: cliBase})
	if r.statusOf(ModelGemini4Hydrogen, *now).Status != ModelStatusQuotaPaused {
		t.Fatal("antigravity 5-hour text must pause")
	}
	if n := r.ResetQuota(ctx, ModelGemini4Hydrogen); n != 1 || r.statusOf(ModelGemini4Hydrogen, *now).Status != ModelStatusReady {
		t.Fatalf("reset quota n=%d", n)
	}
}

func TestRouterDeepAuditQuotaMessage(t *testing.T) {
	rt := &fakeRouterRuntime{fn: failModels(map[string]error{
		ModelClaudeSonnet55Thinking: errors.New("RESOURCE_EXHAUSTED: quota exceeded"),
	})}
	r, _ := newTestRouter(t, rt, PresetOptimalAntigravity)
	res, err := r.Invoke(context.Background(), RoleDeepAuditAndReeval, AIRouterRequest{Base: cliBase})
	if err != nil || res.Model != ModelGemini4Neon || res.Effort != "xhigh" {
		t.Fatalf("%+v %v", res, err)
	}
	want := "Router AI mengalihkan Deep Audit dari Claude Sonnet 5.5 ke Gemini 4 Neon (xhigh) karena batas kuota 5-jam tercapai."
	if got := r.Events()[0].Message; got != want {
		t.Fatalf("message %q", got)
	}
	if got := rt.models(); got[0] != "claude-sonnet-5-5-thinking/thinking" {
		t.Fatalf("effort not passed: %v", got)
	}
}

func TestRouterArgonMigratesToNeon(t *testing.T) {
	rt := &fakeRouterRuntime{fn: failModels(map[string]error{
		ModelGemini4Argon: errors.New("model gemini-4-argon is deprecated and no longer available"),
	})}
	r, now := newTestRouter(t, rt, "")
	preset, _ := LookupRouterPreset(PresetOptimalAntigravity)
	roles := preset.Roles
	roles[RoleSessionGameplanAndFlip] = route(ModelGemini4Argon, "medium", ModelGemini4Carbon, "medium", "", "", 90)
	if _, err := r.SaveConfig(context.Background(), AIRouterConfig{Roles: roles}); err != nil {
		t.Fatal(err)
	}
	res, err := r.Invoke(context.Background(), RoleSessionGameplanAndFlip, AIRouterRequest{Base: cliBase})
	if err != nil || res.Model != ModelGemini4Neon || res.Effort != "medium" {
		t.Fatalf("%+v %v", res, err)
	}
	if got := rt.models(); len(got) != 2 || got[1] != "gemini-4-neon/medium" {
		t.Fatalf("calls %v", got)
	}
	if r.statusOf(ModelGemini4Argon, *now).Status != ModelStatusUnavailable {
		t.Fatal("argon must be UNAVAILABLE")
	}
	cfg, _ := r.Config(context.Background())
	if cfg.Roles[RoleSessionGameplanAndFlip].PrimaryModel != ModelGemini4Neon || cfg.Roles[RoleSessionGameplanAndFlip].PrimaryEffort != "medium" {
		t.Fatalf("config not migrated: %+v", cfg.Roles[RoleSessionGameplanAndFlip])
	}
	if ev := r.Events()[0]; ev.Reason != RouterReasonDeprecated || !strings.Contains(ev.Message, "Gemini 4 Argon ke Gemini 4 Neon (medium)") {
		t.Fatalf("event %+v", ev)
	}
}

func TestRouterAllModelsFailed(t *testing.T) {
	rt := &fakeRouterRuntime{fn: func(context.Context, AIRouterCall) (AIRouterRuntimeResult, error) {
		return AIRouterRuntimeResult{}, errors.New("cli exited with status 2: boom")
	}}
	r, _ := newTestRouter(t, rt, PresetOptimalAntigravity)
	_, err := r.Invoke(context.Background(), RoleDailyResearchJournal, AIRouterRequest{Base: cliBase})
	var all *AllModelsFailedError
	if !errors.Is(err, ErrAllModelsFailed) || !errors.As(err, &all) || len(all.Attempts) != 3 {
		t.Fatalf("expected ErrAllModelsFailed with 3 attempts, got %v", err)
	}
	if _, err := r.Invoke(context.Background(), "bogus", AIRouterRequest{}); !errors.Is(err, ErrUnknownRouterRole) {
		t.Fatalf("unknown role: %v", err)
	}
}

func TestRouterTimeoutTriesNext(t *testing.T) {
	rt := &fakeRouterRuntime{fn: func(ctx context.Context, call AIRouterCall) (AIRouterRuntimeResult, error) {
		if call.Model == ModelGemini4Hydrogen {
			<-ctx.Done()
			return AIRouterRuntimeResult{}, ctx.Err()
		}
		return AIRouterRuntimeResult{Content: "OK"}, nil
	}}
	r, now := newTestRouter(t, rt, "")
	preset, _ := LookupRouterPreset(PresetOptimalAntigravity)
	roles := preset.Roles
	rr := roles[RoleFastScannerAndGuard]
	rr.TimeoutSeconds = 1
	roles[RoleFastScannerAndGuard] = rr
	if _, err := r.SaveConfig(context.Background(), AIRouterConfig{Roles: roles}); err != nil {
		t.Fatal(err)
	}
	res, err := r.Invoke(context.Background(), RoleFastScannerAndGuard, AIRouterRequest{Base: cliBase})
	if err != nil || res.Model != ModelGemini4Neon || res.Attempts[0].Reason != RouterReasonTimeout {
		t.Fatalf("%+v %v", res, err)
	}
	if r.statusOf(ModelGemini4Hydrogen, *now).Status != ModelStatusReady {
		t.Fatal("timeout must not pause the model")
	}
}

func TestRouterLegacyBackwardCompat(t *testing.T) {
	rt := &fakeRouterRuntime{}
	r, _ := newTestRouter(t, rt, "")
	cfg, _ := r.Config(context.Background())
	if cfg.Configured || len(cfg.Roles) != 6 {
		t.Fatalf("legacy config: %+v", cfg)
	}
	base := AIConfig{Mode: AIModeHermes, HermesModel: "hermes-trading"}
	res, err := r.Invoke(context.Background(), RoleDeepAuditAndReeval, AIRouterRequest{Base: base, UserPayload: "x"})
	if err != nil || res.FallbackUsed || res.Model != ModelCustom || res.Effort != EffortDefault {
		t.Fatalf("%+v %v", res, err)
	}
	c := rt.calls[0]
	if c.Model != "" || c.Effort != "" || c.Transport != AIModeHermes || c.Base.HermesModel != "hermes-trading" {
		t.Fatalf("legacy call must use the single AIConfig untouched: %+v", c)
	}
	// Legacy single attempt failure still yields ErrAllModelsFailed.
	rt.fn = func(context.Context, AIRouterCall) (AIRouterRuntimeResult, error) {
		return AIRouterRuntimeResult{}, errors.New("down")
	}
	if _, err := r.Invoke(context.Background(), "", AIRouterRequest{Base: base}); !errors.Is(err, ErrAllModelsFailed) {
		t.Fatalf("expected all failed: %v", err)
	}
}

func TestRouterPersistenceSQLite(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(ctx, t.TempDir()+"/nyx.db")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = st.Close() }()
	if cfg, _ := LoadRouterConfig(ctx, st.DB); cfg.Configured {
		t.Fatal("expected legacy config on empty table")
	}
	rt := &fakeRouterRuntime{fn: failModels(map[string]error{ModelGemini4Hydrogen: &AIRuntimeError{Status: 429, Message: "quota"}})}
	r := NewAIRouter(st.DB, rt)
	cfg, _ := RouterConfigFromPreset(PresetOptimalAntigravity)
	saved, err := r.SaveConfig(ctx, cfg)
	if err != nil || saved.Revision != 1 {
		t.Fatalf("save: %+v %v", saved, err)
	}
	if saved, err = r.SaveConfig(ctx, cfg); err != nil || saved.Revision != 2 {
		t.Fatalf("revision bump: %+v %v", saved, err)
	}
	if _, err := r.Invoke(ctx, "", AIRouterRequest{Base: cliBase}); err != nil {
		t.Fatal(err)
	}
	r2 := NewAIRouter(st.DB, rt)
	loaded, err := r2.Config(ctx)
	if err != nil || loaded.Preset != PresetOptimalAntigravity || loaded.Revision != 2 {
		t.Fatalf("reload: %+v %v", loaded, err)
	}
	var hy AIModelStatus
	for _, s := range r2.Statuses(ctx) {
		if s.Model == ModelGemini4Hydrogen {
			hy = s
		}
	}
	if hy.Status != ModelStatusQuotaPaused || hy.RoleCounters[RoleFastScannerAndGuard].Failures != 1 {
		t.Fatalf("persisted status: %+v", hy)
	}
	if err := r2.ClearConfig(ctx); err != nil {
		t.Fatal(err)
	}
	if cfg, _ := r2.Config(ctx); cfg.Configured {
		t.Fatal("clear must restore legacy")
	}
}

func TestBuildCLICommandForModelEffort(t *testing.T) {
	cmd, err := BuildCLICommandFor(cliBase, ModelGemini4Neon, "high")
	if err != nil || !strings.Contains(cmd, `"$_agy" '--model' 'gemini-4-neon' '--effort' 'high'`) {
		t.Fatalf("antigravity cmd %q %v", cmd, err)
	}
	tpl := cliBase
	tpl.CLIExtraArgs = "--reasoning {{effort}} --model={{model}}"
	cmd, err = BuildCLICommandFor(tpl, ModelGemini4Neon, "xhigh")
	if err != nil || strings.Contains(cmd, "'--effort'") || !strings.Contains(cmd, `'--reasoning' 'xhigh' '--model=gemini-4-neon'`) {
		t.Fatalf("template cmd %q %v", cmd, err)
	}
	cmd, err = BuildCLICommandFor(tpl, "", "")
	if err != nil || strings.Contains(cmd, "reasoning") || strings.Contains(cmd, "--model") {
		t.Fatalf("empty placeholders must drop flags: %q %v", cmd, err)
	}
	codex := AIConfig{Mode: AIModeCLI, CLIHostID: "vps", CLITool: CLIToolCodex}
	cmd, err = BuildCLICommandFor(codex, "gpt-x", "low")
	if err != nil || !strings.Contains(cmd, `'-m' 'gpt-x' '-c' 'model_reasoning_effort=low'`) {
		t.Fatalf("codex cmd %q %v", cmd, err)
	}
	if _, err := BuildCLICommandFor(cliBase, "bad model;", ""); err == nil {
		t.Fatal("expected invalid model error")
	}
}

func TestRouterCustomSlotCarriesOwnModelID(t *testing.T) {
	base, _ := LookupRouterPreset(PresetOptimalAntigravity)
	roles := map[string]AIRoleRoute{}
	for k, v := range base.Roles {
		roles[k] = v
	}
	rr := roles[RoleDeepAuditAndReeval]
	rr.PrimaryModel, rr.PrimaryEffort = "custom:Anthropic/Claude-Opus.4", ""
	rr.Fallback1Model, rr.Fallback1Effort = ModelGemini4Neon, ""
	rr.Fallback2Model, rr.Fallback2Effort = "custom:qwen3-coder", "high"
	roles[RoleDeepAuditAndReeval] = rr
	cfg, err := ValidateRouterConfig(AIRouterConfig{Roles: roles})
	if err != nil {
		t.Fatal(err)
	}
	got := cfg.Roles[RoleDeepAuditAndReeval]
	if got.PrimaryModel != "custom:Anthropic/Claude-Opus.4" || got.PrimaryEffort != EffortDefault {
		t.Fatalf("custom slot must keep id case and default effort: %+v", got)
	}
	chain := routeChain(got)
	if len(chain) != 3 || chain[0].runtimeModel() != "Anthropic/Claude-Opus.4" || chain[2].runtimeModel() != "qwen3-coder" || chain[1].runtimeModel() != ModelGemini4Neon {
		t.Fatalf("chain: %+v", chain)
	}
	rr.PrimaryModel = "custom:bad;id"
	roles[RoleDeepAuditAndReeval] = rr
	if _, err := ValidateRouterConfig(AIRouterConfig{Roles: roles}); !errors.Is(err, ErrInvalidRouterConfig) {
		t.Fatalf("unsafe id must fail: %v", err)
	}
	rr.PrimaryModel, rr.PrimaryEffort = "custom:ok", "xhigh"
	roles[RoleDeepAuditAndReeval] = rr
	if _, err := ValidateRouterConfig(AIRouterConfig{Roles: roles}); !errors.Is(err, ErrInvalidRouterConfig) {
		t.Fatalf("custom xhigh must fail: %v", err)
	}
}

func TestRouterQuotaNoticeAsSuccessFallsBack(t *testing.T) {
	rt := &fakeRouterRuntime{fn: func(_ context.Context, c AIRouterCall) (AIRouterRuntimeResult, error) {
		if c.Model == ModelGemini4Hydrogen {
			return AIRouterRuntimeResult{Content: "Individual quota reached. Resets in 124h."}, nil
		}
		return AIRouterRuntimeResult{Content: `{"actions":[]}`}, nil
	}}
	r, _ := newTestRouter(t, rt, PresetOptimalAntigravity)
	res, err := r.Invoke(context.Background(), "", AIRouterRequest{Base: cliBase, UserPayload: "{}"})
	if err != nil {
		t.Fatal(err)
	}
	if !res.FallbackUsed || res.Attempts[0].Outcome != AttemptFailed || res.Attempts[0].Reason != RouterReasonQuota {
		t.Fatalf("attempts: %+v", res.Attempts)
	}
	if isQuotaReply("Market looks exhausted after 5h of selling.") || isQuotaReply(`{"analysis":"quota reached"}`) {
		t.Fatal("normal analysis must not be read as a quota notice")
	}
}
