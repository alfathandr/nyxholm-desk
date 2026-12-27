package tradingx

import (
	"context"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/pgtest"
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
	return AIRouterRuntimeResult{Content: "OK", EngineType: call.Transport, ModelName: "hermes-profile-model"}, nil
}

func newTestRouter(rt AIRouterRuntime) (*AIRouter, *time.Time) {
	now := time.Date(2026, 12, 12, 8, 0, 0, 0, time.UTC)
	r := NewAIRouter(nil, rt)
	r.Now = func() time.Time { return now }
	return r, &now
}

type failHookRecorder struct {
	mu    sync.Mutex
	fails []*AllModelsFailedError
}

func (h *failHookRecorder) OnFallback(context.Context, AIRouterEvent) {}
func (h *failHookRecorder) OnAllFailed(_ context.Context, err *AllModelsFailedError) {
	h.mu.Lock()
	h.fails = append(h.fails, err)
	h.mu.Unlock()
}

func TestSingleRouterCatalogAndPresets(t *testing.T) {
	if len(AIRouterCatalog()) != 1 || len(AIRouterPresets()) != 1 || len(AIRouterRoles()) != 6 {
		t.Fatalf("expected single catalog/preset and 6 roles")
	}
	cfg := LegacyRouterConfig()
	for _, r := range AIRouterRoles() {
		rr := cfg.Roles[r.ID]
		if rr.PrimaryModel != ModelHermesDefault || rr.PrimaryEffort != EffortDefault || rr.TimeoutSeconds <= 0 {
			t.Fatalf("role %s: %+v", r.ID, rr)
		}
	}
	if cfg.Roles[RoleWhatsAppMessageComposer].TimeoutSeconds != 4 || cfg.Roles[RoleDailyResearchJournal].TimeoutSeconds != 240 {
		t.Fatalf("role timeouts: %+v", cfg.Roles)
	}
}

func TestSingleRouterValidationRejectsMultiModel(t *testing.T) {
	for _, bad := range []AIRoleRoute{
		{PrimaryModel: "gemini-4-neon", TimeoutSeconds: 30},
		{PrimaryModel: ModelHermesDefault, PrimaryEffort: EffortHigh, TimeoutSeconds: 30},
		{PrimaryModel: ModelHermesDefault, TimeoutSeconds: 0},
		{PrimaryModel: ModelHermesDefault, TimeoutSeconds: 9999},
	} {
		if _, err := ValidateRoleRoute(bad); err == nil {
			t.Fatalf("expected error for %+v", bad)
		}
	}
	if _, err := ValidateRouterConfig(AIRouterConfig{Preset: "optimal_antigravity"}); err == nil {
		t.Fatal("unknown preset must be rejected")
	}
	cfg, err := ValidateRouterConfig(AIRouterConfig{Roles: map[string]AIRoleRoute{
		RoleFastScannerAndGuard: {PrimaryModel: ModelHermesDefault, TimeoutSeconds: 20},
		"position_guardian":     {},
	}})
	if err != nil || cfg.Roles[RoleFastScannerAndGuard].TimeoutSeconds != 20 {
		t.Fatalf("timeout override: %v %+v", err, cfg)
	}
	if _, ok := cfg.Roles["position_guardian"]; ok {
		t.Fatal("retired role must be dropped")
	}
}

func TestSingleRouterUsesHermesProfileDefaultModel(t *testing.T) {
	rt := &fakeRouterRuntime{}
	r, _ := newTestRouter(rt)
	res, err := r.Invoke(context.Background(), RoleFastScannerAndGuard, AIRouterRequest{Base: AIConfig{Mode: AIModeHermes, HermesProfileID: "p1"}})
	if err != nil {
		t.Fatal(err)
	}
	if len(rt.calls) != 1 {
		t.Fatalf("calls=%d", len(rt.calls))
	}
	c := rt.calls[0]
	if c.Model != "" || c.Provider != "" || c.Effort != "" || c.ProfileID != "" {
		t.Fatalf("runtime must get no model override: %+v", c)
	}
	if res.Model != ModelHermesDefault || res.FallbackUsed || len(res.Attempts) != 1 || res.ModelName != "hermes-profile-model" {
		t.Fatalf("result: %+v", res)
	}
}

func TestSingleRouterQuotaPausesAndHolds(t *testing.T) {
	rt := &fakeRouterRuntime{fn: func(context.Context, AIRouterCall) (AIRouterRuntimeResult, error) {
		return AIRouterRuntimeResult{}, &AIRuntimeError{Status: 429, Message: "Too Many Requests"}
	}}
	r, now := newTestRouter(rt)
	hook := &failHookRecorder{}
	r.AddHook(hook)
	_, err := r.Invoke(context.Background(), RoleDeepAuditAndReeval, AIRouterRequest{})
	var all *AllModelsFailedError
	if !errors.As(err, &all) || !errors.Is(err, ErrAllModelsFailed) || len(all.Attempts) != 1 || all.Attempts[0].ErrorKind != ErrKindQuota {
		t.Fatalf("err=%v", err)
	}
	if st := r.statusOf(ModelHermesDefault, *now); st.Status != ModelStatusQuotaPaused || st.Health != HealthLimit {
		t.Fatalf("status: %+v", st)
	}
	// Paused: no new runtime call, still a hold.
	if _, err := r.Invoke(context.Background(), RoleFastScannerAndGuard, AIRouterRequest{}); err == nil || len(rt.calls) != 1 {
		t.Fatalf("paused router must not call runtime: err=%v calls=%d", err, len(rt.calls))
	}
	if len(hook.fails) != 2 {
		t.Fatalf("fail hook count=%d", len(hook.fails))
	}
	// Test Call probes ignore the pause.
	_, _ = r.Invoke(context.Background(), RoleFastScannerAndGuard, AIRouterRequest{IgnorePause: true})
	if len(rt.calls) != 2 {
		t.Fatalf("IgnorePause must call runtime, calls=%d", len(rt.calls))
	}
	// Pause expires.
	*now = now.Add(RouterPauseDuration + time.Second)
	if r.Paused(context.Background()) {
		t.Fatal("pause should expire")
	}
	rt.fn = nil
	if _, err := r.Invoke(context.Background(), RoleFastScannerAndGuard, AIRouterRequest{}); err != nil {
		t.Fatal(err)
	}
	if st := r.statusOf(ModelHermesDefault, *now); st.Health != HealthOK {
		t.Fatalf("health: %+v", st)
	}
}

func TestSingleRouterResetQuotaAndExternalFailure(t *testing.T) {
	r, now := newTestRouter(&fakeRouterRuntime{})
	r.RecordFailure(context.Background(), RoleFastScannerAndGuard, &AIRuntimeError{Status: 429, Message: "quota"})
	if !r.Paused(context.Background()) {
		t.Fatal("quota failure from live chat must pause")
	}
	if n := r.ResetQuota(context.Background(), ""); n != 1 || r.statusOf(ModelHermesDefault, *now).Status != ModelStatusReady {
		t.Fatalf("reset=%d", n)
	}
}

func TestSingleRouterTimeoutAndQuotaNotice(t *testing.T) {
	rt := &fakeRouterRuntime{fn: func(ctx context.Context, _ AIRouterCall) (AIRouterRuntimeResult, error) {
		<-ctx.Done()
		return AIRouterRuntimeResult{}, ctx.Err()
	}}
	r := NewAIRouter(nil, rt)
	cfg := LegacyRouterConfig()
	rr := cfg.Roles[RoleWhatsAppMessageComposer]
	rr.TimeoutSeconds = 1
	cfg.Roles[RoleWhatsAppMessageComposer] = rr
	if _, err := r.SaveConfig(context.Background(), cfg); err != nil {
		t.Fatal(err)
	}
	_, err := r.Invoke(context.Background(), RoleWhatsAppMessageComposer, AIRouterRequest{})
	var all *AllModelsFailedError
	if !errors.As(err, &all) || all.Attempts[0].ErrorKind != ErrKindTimeout || !strings.Contains(all.Attempts[0].Error, "timeout after 1s") {
		t.Fatalf("err=%v", err)
	}

	rt2 := &fakeRouterRuntime{fn: func(context.Context, AIRouterCall) (AIRouterRuntimeResult, error) {
		return AIRouterRuntimeResult{Content: "Error: quota exceeded for this account"}, nil
	}}
	r2, _ := newTestRouter(rt2)
	if _, err := r2.Invoke(context.Background(), RoleFastScannerAndGuard, AIRouterRequest{}); err == nil || !r2.Paused(context.Background()) {
		t.Fatalf("quota notice reply must pause: %v", err)
	}
}

func TestSingleRouterUnknownRole(t *testing.T) {
	r, _ := newTestRouter(&fakeRouterRuntime{})
	if _, err := r.Invoke(context.Background(), "nope", AIRouterRequest{}); !errors.Is(err, ErrUnknownRouterRole) {
		t.Fatalf("err=%v", err)
	}
}

func TestSingleRouterPersistence(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(ctx, pgtest.URL(t))
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = st.Close() }()
	rt := &fakeRouterRuntime{fn: func(context.Context, AIRouterCall) (AIRouterRuntimeResult, error) {
		return AIRouterRuntimeResult{}, &AIRuntimeError{Status: 429, Message: "quota"}
	}}
	r := NewAIRouter(st.DB, rt)
	cfg := LegacyRouterConfig()
	rr := cfg.Roles[RoleDeepAuditAndReeval]
	rr.TimeoutSeconds = 77
	cfg.Roles[RoleDeepAuditAndReeval] = rr
	if _, err := r.SaveConfig(ctx, cfg); err != nil {
		t.Fatal(err)
	}
	_, _ = r.Invoke(ctx, RoleDeepAuditAndReeval, AIRouterRequest{})

	// Simulate legacy multi-model rows left in an upgraded database.
	if _, err := st.DB.ExecContext(ctx, `INSERT INTO trading_ai_model_status (model, status, updated_at) VALUES ('gemini-4-neon', 'READY', 1)`); err != nil {
		t.Fatal(err)
	}
	if _, err := st.DB.ExecContext(ctx, `INSERT INTO trading_ai_config (id, mode, hermes_profile_id, hermes_model, hermes_provider, updated_at) VALUES (1, 'hermes', 'p1', 'gemini-4-neon', 'antigravity', 1)`); err != nil {
		t.Fatal(err)
	}
	loadedAI, err := LoadAIConfig(ctx, st.DB)
	if err != nil || loadedAI.HermesModel != "" || loadedAI.HermesProvider != "" {
		t.Fatalf("LoadAIConfig must strip legacy overrides: %v %+v", err, loadedAI)
	}

	r2 := NewAIRouter(st.DB, &fakeRouterRuntime{})
	got, err := r2.Config(ctx)
	if err != nil || !got.Configured || got.Roles[RoleDeepAuditAndReeval].TimeoutSeconds != 77 || got.Roles[RoleDeepAuditAndReeval].PrimaryModel != ModelHermesDefault {
		t.Fatalf("config: %v %+v", err, got)
	}
	if statuses := r2.Statuses(ctx); len(statuses) != 1 || statuses[0].Model != ModelHermesDefault {
		t.Fatalf("Statuses must only report the single Hermes model, got %+v", statuses)
	}
	if !r2.Paused(ctx) {
		t.Fatal("quota pause must persist across router instances")
	}
	if err := r2.ClearConfig(ctx); err != nil {
		t.Fatal(err)
	}
	cleared, err := r2.Config(ctx)
	if err != nil || cleared.Configured {
		t.Fatalf("cleared config must have configured=false: %v %+v", err, cleared)
	}
}
