package tradingx

import (
	"context"
	"errors"
	"testing"
	"time"
)

func TestParseModelRef(t *testing.T) {
	cases := []struct {
		in       string
		provider string
		model    string
		bad      bool
	}{
		{in: "claude-sonnet-5-5", model: "claude-sonnet-5-5"},
		{in: "custom:claude-sonnet-5-5", model: "claude-sonnet-5-5"},
		{in: "anthropic/claude-sonnet-5-5", provider: "anthropic", model: "claude-sonnet-5-5"},
		{in: "custom:openrouter/anthropic/claude-sonnet-4.6", provider: "openrouter", model: "anthropic/claude-sonnet-4.6"},
		{in: "brand-new/model-x9", provider: "brand-new", model: "model-x9"},
		{in: "  anthropic/claude-sonnet-5-5  ", provider: "anthropic", model: "claude-sonnet-5-5"},
		{in: "/leading-slash", model: "/leading-slash"},
		{in: "", bad: true},
		{in: "custom:", bad: true},
		{in: "model with space", bad: true},
		{in: "model;rm -rf", bad: true},
	}
	for _, c := range cases {
		ref, err := ParseModelRef(c.in)
		if c.bad {
			if !errors.Is(err, ErrInvalidRouterConfig) {
				t.Errorf("%q: expected ErrInvalidRouterConfig, got %v", c.in, err)
			}
			continue
		}
		if err != nil || ref.Provider != c.provider || ref.Model != c.model {
			t.Errorf("%q: got %+v %v, want provider=%q model=%q", c.in, ref, err, c.provider, c.model)
		}
	}
}

var (
	testCatalogModels = []CatalogModel{
		{Provider: "anthropic", ID: "claude-sonnet-5-5", ProfileID: "p-desk"},
		{Provider: "openrouter", ID: "anthropic/claude-sonnet-4.6", ProfileID: "p-desk"},
		{Provider: "antigravity-subscription-directsdk", ID: "gemini-4-neon", ProfileID: "p-agy"},
	}
	testCatalogProviders = []CatalogProvider{
		{Slug: "anthropic", Label: "Anthropic", Configured: true, ProfileID: "p-desk"},
		{Slug: "openrouter", Label: "OpenRouter", Configured: true, ProfileID: "p-desk"},
		{Slug: "antigravity-subscription-directsdk", Label: "Antigravity", Configured: true, ProfileID: "p-agy"},
		{Slug: "openai", Label: "OpenAI", Configured: false, ProfileID: "p-desk"},
	}
)

func TestResolveModelRefUsesCatalogAsSuggestionOnly(t *testing.T) {
	// A bare id picks up the provider that advertises it, and that provider's profile.
	r, err := ResolveModelRef("claude-sonnet-5-5", "", testCatalogModels, testCatalogProviders)
	if err != nil || r.Provider != "anthropic" || r.Model != "claude-sonnet-5-5" || !r.Known || r.ProfileID != "p-desk" || !r.Configured {
		t.Fatalf("bare id: %+v %v", r, err)
	}
	// "provider/model" with a catalog provider splits into provider and model.
	r, _ = ResolveModelRef("anthropic/claude-sonnet-5-5", "", testCatalogModels, testCatalogProviders)
	if r.Provider != "anthropic" || r.Model != "claude-sonnet-5-5" || !r.Known {
		t.Fatalf("provider/model: %+v", r)
	}
	// An aggregator id whose prefix is not a provider stays a whole model id.
	r, _ = ResolveModelRef("anthropic/claude-sonnet-4.6", "openrouter", testCatalogModels, testCatalogProviders)
	if r.Provider != "openrouter" || r.Model != "anthropic/claude-sonnet-4.6" || !r.Known {
		t.Fatalf("explicit provider keeps aggregator id: %+v", r)
	}
	// A brand-new model on a known provider is NOT rejected: it is flagged and kept as typed.
	r, err = ResolveModelRef("anthropic/claude-sonnet-9-9", "", testCatalogModels, testCatalogProviders)
	if err != nil || r.Provider != "anthropic" || r.Model != "claude-sonnet-9-9" || r.Known || r.Message == "" {
		t.Fatalf("unlisted model must be accepted with a hint: %+v %v", r, err)
	}
	// An unknown provider is kept as typed (the catalog is not a whitelist) with a hint.
	r, err = ResolveModelRef("newlab/model-x", "", testCatalogModels, testCatalogProviders)
	if err != nil || r.Model != "newlab/model-x" || r.ProviderKnown || r.Message != "" && r.Provider != "" {
		t.Fatalf("unknown provider prefix stays whole id: %+v %v", r, err)
	}
	r, err = ResolveModelRef("model-x", "newlab", testCatalogModels, testCatalogProviders)
	if err != nil || r.Provider != "newlab" || r.ProviderKnown || r.Message == "" {
		t.Fatalf("explicit unknown provider must be flagged, not rejected: %+v %v", r, err)
	}
	// A provider that is listed but not logged in says so clearly.
	r, _ = ResolveModelRef("openai/gpt-9", "", testCatalogModels, testCatalogProviders)
	if r.Configured || !r.ProviderKnown || r.Message == "" {
		t.Fatalf("unconfigured provider must be reported: %+v", r)
	}
	// Syntax errors are the only hard failure.
	if _, err := ResolveModelRef("bad id", "", testCatalogModels, testCatalogProviders); !errors.Is(err, ErrInvalidRouterConfig) {
		t.Fatalf("bad id: %v", err)
	}
	if _, err := ResolveModelRef("ok-model", "bad provider!", nil, nil); !errors.Is(err, ErrInvalidRouterConfig) {
		t.Fatalf("bad provider: %v", err)
	}
}

func TestClaudeOnlyPreset(t *testing.T) {
	cfg, err := RouterConfigFromPreset(PresetClaudeOnly)
	if err != nil {
		t.Fatal(err)
	}
	for _, role := range routerRoles {
		rr := cfg.Roles[role.ID]
		if rr.PrimaryModel != CustomSlotPrefix+ClaudeOnlyModel || rr.PrimaryProvider != ClaudeOnlyProvider {
			t.Fatalf("%s must route to anthropic/claude-sonnet-5-5, got %+v", role.ID, rr)
		}
		if rr.PrimaryEffort == EffortLow {
			t.Fatalf("%s: Claude Sonnet 5.5 has no low effort", role.ID)
		}
	}
	if cfg.Roles[RoleDeepAuditAndReeval].PrimaryEffort != EffortThinking || cfg.Roles[RoleFastScannerAndGuard].PrimaryEffort != EffortMedium {
		t.Fatalf("effort per role: %+v", cfg.Roles)
	}
	// Antigravity presets are untouched.
	for _, id := range []string{PresetOptimalAntigravity, PresetSingleNeonAutoEffort, PresetFullHydrogen} {
		if _, err := RouterConfigFromPreset(id); err != nil {
			t.Fatalf("%s: %v", id, err)
		}
	}
	// "low" is rejected for Claude Sonnet 5.5; thinking, high and medium are accepted.
	bad := cfg.Roles[RoleFastScannerAndGuard]
	bad.PrimaryEffort = EffortLow
	if _, err := ValidateRoleRoute(bad); !errors.Is(err, ErrInvalidRouterConfig) {
		t.Fatalf("low must be rejected for claude-sonnet-5-5: %v", err)
	}
	for _, e := range []string{EffortThinking, EffortHigh, EffortMedium} {
		ok := cfg.Roles[RoleFastScannerAndGuard]
		ok.PrimaryEffort = e
		if _, err := ValidateRoleRoute(ok); err != nil {
			t.Fatalf("%s must be accepted: %v", e, err)
		}
	}
	// Provider and profile only apply to custom slots.
	cat := cfg.Roles[RoleFastScannerAndGuard]
	cat.PrimaryModel, cat.PrimaryEffort = ModelGemini4Neon, EffortLow
	if _, err := ValidateRoleRoute(cat); !errors.Is(err, ErrInvalidRouterConfig) {
		t.Fatalf("provider on a catalog model must be rejected: %v", err)
	}
}

func TestClassifyErrorKind(t *testing.T) {
	cases := []struct {
		err      error
		timedOut bool
		want     string
	}{
		{errors.New("hermes advise failed: hermesx: hermes agent unavailable"), false, ErrKindNetwork},
		{&AIRuntimeError{Status: 429, Message: "slow down"}, false, ErrKindQuota},
		{errors.New("Antigravity usage limit reached, resets in 5 hours"), false, ErrKindQuota},
		{&AIRuntimeError{Status: 401, Message: "Hermes Agent rejected the API key"}, false, ErrKindConfig},
		{&AIRuntimeError{Status: 404, Message: "Hermes endpoint or profile is unavailable"}, false, ErrKindConfig},
		{errors.New("provider \"anthropic\" not found"), false, ErrKindConfig},
		{&AIRuntimeError{Status: 502, Message: "Hermes upstream is unavailable"}, false, ErrKindNetwork},
		{errors.New("context deadline exceeded"), true, ErrKindTimeout},
		{errors.New("model claude-x does not exist"), false, ErrKindUnavailable},
		{errors.New("something odd"), false, ErrKindError},
	}
	for _, c := range cases {
		if got := ClassifyErrorKind(c.err, c.timedOut); got != c.want {
			t.Errorf("%v: got %s want %s", c.err, got, c.want)
		}
	}
}

// Claude on Anthropic keeps serving while Antigravity is on its quota limit: the limit pauses the
// Antigravity provider, never the healthy one, and the router does not fall back onto a limited provider.
func TestRouterProviderLimitDoesNotBlockOtherProviderAndNeverFallsBackToLimited(t *testing.T) {
	rt := &fakeRouterRuntime{fn: func(_ context.Context, call AIRouterCall) (AIRouterRuntimeResult, error) {
		if call.Provider == "antigravity-subscription-directsdk" {
			return AIRouterRuntimeResult{}, &AIRuntimeError{Status: 429, Message: "usage limit reached"}
		}
		return AIRouterRuntimeResult{Content: "OK", EngineType: call.Transport, ModelName: call.Model, Provider: call.Provider}, nil
	}}
	r, now := newTestRouter(t, rt, "")
	cfg := AIRouterConfig{Preset: PresetCustom, Roles: map[string]AIRoleRoute{}}
	for _, role := range routerRoles {
		cfg.Roles[role.ID] = AIRoleRoute{
			PrimaryModel: CustomSlotPrefix + "gemini-4-neon", PrimaryEffort: EffortDefault, PrimaryProvider: "antigravity-subscription-directsdk",
			Fallback1Model: CustomSlotPrefix + "gemini-4-carbon", Fallback1Effort: EffortDefault, Fallback1Provider: "antigravity-subscription-directsdk",
			Fallback2Model: CustomSlotPrefix + "claude-sonnet-5-5", Fallback2Effort: EffortMedium, Fallback2Provider: "anthropic", Fallback2ProfileID: "p-desk",
			TimeoutSeconds: 30,
		}
	}
	if _, err := r.SaveConfig(context.Background(), cfg); err != nil {
		t.Fatal(err)
	}
	res, err := r.Invoke(context.Background(), RoleFastScannerAndGuard, AIRouterRequest{Base: AIConfig{Mode: AIModeHermes}})
	if err != nil || res.Model != "custom:anthropic/claude-sonnet-5-5" || !res.FallbackUsed {
		t.Fatalf("expected the healthy Anthropic slot to answer: %+v %v", res, err)
	}
	last := rt.calls[len(rt.calls)-1]
	if last.Provider != "anthropic" || last.ProfileID != "p-desk" || last.Model != "claude-sonnet-5-5" {
		t.Fatalf("provider/profile must reach the runtime: %+v", last)
	}
	// Quota on the first Antigravity model paused the whole provider, so carbon (same provider) was skipped.
	if got := rt.models(); len(got) != 2 {
		t.Fatalf("carbon on the limited provider must not be tried: %v", got)
	}
	if st := r.statusOf("provider:antigravity-subscription-directsdk", *now); st.Status != ModelStatusQuotaPaused || st.Health != HealthLimit {
		t.Fatalf("provider must be paused as LIMIT: %+v", st)
	}
	// The next cycle goes straight to Anthropic: no call at all to the limited provider.
	rt.mu.Lock()
	rt.calls = nil
	rt.mu.Unlock()
	res, err = r.Invoke(context.Background(), RoleFastScannerAndGuard, AIRouterRequest{Base: AIConfig{Mode: AIModeHermes}})
	if err != nil || res.Provider != "anthropic" {
		t.Fatalf("second cycle: %+v %v", res, err)
	}
	if got := rt.models(); len(got) != 1 {
		t.Fatalf("only the healthy provider may be called: %v", got)
	}
	// If the healthy provider also fails, the chain holds: nothing falls back to the limited one.
	rt.mu.Lock()
	rt.fn = func(context.Context, AIRouterCall) (AIRouterRuntimeResult, error) {
		return AIRouterRuntimeResult{}, errors.New("hermes advise failed: hermesx: hermes agent unavailable")
	}
	rt.calls = nil
	rt.mu.Unlock()
	_, err = r.Invoke(context.Background(), RoleFastScannerAndGuard, AIRouterRequest{Base: AIConfig{Mode: AIModeHermes}})
	var all *AllModelsFailedError
	if !errors.As(err, &all) {
		t.Fatalf("expected all-failed hold, got %v", err)
	}
	for _, c := range rt.calls {
		if c.Provider == "antigravity-subscription-directsdk" {
			t.Fatalf("fell back onto a limited provider: %+v", c)
		}
	}
	st := r.statusOf("custom:anthropic/claude-sonnet-5-5", *now)
	if st.Health != HealthFailed || st.LastErrorKind != ErrKindNetwork || st.LastError == "" {
		t.Fatalf("network failure must read as FAILED/network with the real error: %+v", st)
	}
}

func TestRouterHealthBadgeFollowsLastResult(t *testing.T) {
	var fail error
	rt := &fakeRouterRuntime{fn: func(context.Context, AIRouterCall) (AIRouterRuntimeResult, error) {
		if fail != nil {
			return AIRouterRuntimeResult{}, fail
		}
		return AIRouterRuntimeResult{Content: "OK"}, nil
	}}
	r, now := newTestRouter(t, rt, PresetClaudeOnly)
	key := "custom:anthropic/claude-sonnet-5-5"
	if st := r.statusOf(key, *now); st.Health != HealthUnknown {
		t.Fatalf("never called must be unknown, got %s", st.Health)
	}
	call := func() error {
		_, err := r.Invoke(context.Background(), RoleDeepAuditAndReeval, AIRouterRequest{Base: AIConfig{Mode: AIModeHermes}, IgnorePause: true})
		return err
	}
	if err := call(); err != nil {
		t.Fatal(err)
	}
	if st := r.statusOf(key, *now); st.Health != HealthOK || st.LastOKAt == 0 {
		t.Fatalf("after success: %+v", st)
	}
	*now = now.Add(time.Minute)
	fail = errors.New("hermes advise failed: provider \"anthropic\" not found")
	_ = call()
	if st := r.statusOf(key, *now); st.Health != HealthFailed || st.LastErrorKind != ErrKindConfig {
		t.Fatalf("config failure: %+v", st)
	}
	*now = now.Add(time.Minute)
	fail = &AIRuntimeError{Status: 429, Message: "usage limit reached"}
	_ = call()
	if st := r.statusOf(key, *now); st.Health != HealthLimit || st.PausedUntil == 0 {
		t.Fatalf("quota failure: %+v", st)
	}
	*now = now.Add(time.Minute)
	fail = nil
	if err := call(); err != nil {
		t.Fatal(err)
	}
	if st := r.statusOf(key, *now); st.Health != HealthOK || st.Status != ModelStatusReady {
		t.Fatalf("recovery: %+v", st)
	}
}

func TestRouterOnlySlotTestsExactlyOneModel(t *testing.T) {
	rt := &fakeRouterRuntime{}
	r, _ := newTestRouter(t, rt, PresetOptimalAntigravity)
	res, err := r.Invoke(context.Background(), RoleDeepAuditAndReeval, AIRouterRequest{Base: AIConfig{Mode: AIModeHermes}, OnlySlot: "fallback1"})
	if err != nil || res.Model != ModelGemini4Neon || len(rt.calls) != 1 {
		t.Fatalf("only fallback1 must be called: %+v %v calls=%d", res, err, len(rt.calls))
	}
	if _, err := r.Invoke(context.Background(), RoleWhatsAppMessageComposer, AIRouterRequest{Base: AIConfig{Mode: AIModeHermes}, OnlySlot: "fallback2"}); !errors.Is(err, ErrInvalidRouterConfig) {
		t.Fatalf("missing slot must be an invalid request: %v", err)
	}
}
