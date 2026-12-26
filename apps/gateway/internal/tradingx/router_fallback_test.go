package tradingx

import (
	"context"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"
)

type failHookRecorder struct {
	mu       sync.Mutex
	switches []AIRouterEvent
	failed   []*AllModelsFailedError
}

func (h *failHookRecorder) OnFallback(_ context.Context, ev AIRouterEvent) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.switches = append(h.switches, ev)
}

func (h *failHookRecorder) OnAllFailed(_ context.Context, err *AllModelsFailedError) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.failed = append(h.failed, err)
}

// Primary and fallback1 both hit their 5-hour quota: fallback2 answers, both are paused, and
// the next call goes straight to fallback2 without calling the paused models.
func TestRouterQuotaOnTwoModelsReachesFallback2(t *testing.T) {
	quota := errors.New("RESOURCE_EXHAUSTED: You have reached the 5-hour limit for this model")
	rt := &fakeRouterRuntime{fn: failModels(map[string]error{
		ModelGemini4Hydrogen: quota,
		ModelGemini4Neon:     &AIRuntimeError{Status: 429, Message: "Too Many Requests"},
	})}
	r, now := newTestRouter(t, rt, PresetOptimalAntigravity)
	hook := &failHookRecorder{}
	r.AddHook(hook)
	ctx := context.Background()

	res, err := r.Invoke(ctx, RoleFastScannerAndGuard, AIRouterRequest{Base: hermesBase})
	if err != nil {
		t.Fatal(err)
	}
	if res.Model != ModelGemini4Carbon || !res.FallbackUsed || len(res.Attempts) != 3 {
		t.Fatalf("expected carbon via fallback2, got %+v", res)
	}
	for i, a := range res.Attempts[:2] {
		if a.Outcome != AttemptFailed || a.Reason != RouterReasonQuota {
			t.Fatalf("attempt %d: %+v", i, a)
		}
	}
	for _, m := range []string{ModelGemini4Hydrogen, ModelGemini4Neon} {
		if st := r.statusOf(m, *now); st.Status != ModelStatusQuotaPaused || st.PausedUntil <= now.Unix() {
			t.Fatalf("%s must be quota paused: %+v", m, st)
		}
	}
	if len(hook.switches) != 2 || len(hook.failed) != 0 {
		t.Fatalf("hook switches=%d failed=%d", len(hook.switches), len(hook.failed))
	}
	if !strings.Contains(hook.switches[1].Message, "ke Gemini 4 Carbon (low)") {
		t.Fatalf("switch message %q", hook.switches[1].Message)
	}

	rt.mu.Lock()
	rt.calls = nil
	rt.mu.Unlock()
	res, err = r.Invoke(ctx, RoleFastScannerAndGuard, AIRouterRequest{Base: hermesBase})
	if err != nil || res.Model != ModelGemini4Carbon {
		t.Fatalf("second call: %+v %v", res, err)
	}
	if got := rt.models(); len(got) != 1 || got[0] != "gemini-4-carbon/low" {
		t.Fatalf("paused models must be skipped, calls=%v", got)
	}
}

// Once Gemini 4 Argon is known UNAVAILABLE, a route that still names it (the owner picked it
// again) is served by Neon with the same effort, without calling Argon at all.
func TestRouterKnownUnavailableArgonIsReplacedByNeonUpFront(t *testing.T) {
	rt := &fakeRouterRuntime{fn: failModels(map[string]error{
		ModelGemini4Argon: errors.New("404 model gemini-4-argon not found"),
	})}
	r, now := newTestRouter(t, rt, "")
	preset, _ := LookupRouterPreset(PresetOptimalAntigravity)
	roles := preset.Roles
	roles[RoleDeepAuditAndReeval] = route(ModelGemini4Argon, EffortHigh, ModelGemini4Carbon, EffortHigh, "", "", 120)
	ctx := context.Background()
	if _, err := r.SaveConfig(ctx, AIRouterConfig{Roles: roles}); err != nil {
		t.Fatal(err)
	}
	if _, err := r.Invoke(ctx, RoleDeepAuditAndReeval, AIRouterRequest{Base: hermesBase}); err != nil {
		t.Fatal(err)
	}
	if r.statusOf(ModelGemini4Argon, *now).Status != ModelStatusUnavailable {
		t.Fatal("argon must be UNAVAILABLE after the first failure")
	}

	// Owner selects Argon again; the router must not spend a call on it.
	if _, err := r.SaveConfig(ctx, AIRouterConfig{Roles: roles}); err != nil {
		t.Fatal(err)
	}
	rt.mu.Lock()
	rt.calls = nil
	rt.mu.Unlock()
	res, err := r.Invoke(ctx, RoleDeepAuditAndReeval, AIRouterRequest{Base: hermesBase})
	if err != nil {
		t.Fatal(err)
	}
	if res.Model != ModelGemini4Neon || res.Effort != EffortHigh {
		t.Fatalf("expected neon/high, got %s/%s", res.Model, res.Effort)
	}
	for _, c := range rt.models() {
		if strings.HasPrefix(c, ModelGemini4Argon) {
			t.Fatalf("argon must not be called again, calls=%v", rt.models())
		}
	}
	if got := rt.models(); len(got) != 1 || got[0] != "gemini-4-neon/high" {
		t.Fatalf("calls %v", got)
	}
}

// Every model of the chain fails: the caller gets ErrAllModelsFailed (the HTTP handler turns it
// into 502 + X-Trading-AI-Hold, so the engine opens no new position) and fail hooks are told once.
func TestRouterAllModelsFailedNotifiesFailHookOnce(t *testing.T) {
	rt := &fakeRouterRuntime{fn: func(context.Context, AIRouterCall) (AIRouterRuntimeResult, error) {
		return AIRouterRuntimeResult{}, &AIRuntimeError{Status: 429, Message: "quota exceeded"}
	}}
	r, now := newTestRouter(t, rt, PresetOptimalAntigravity)
	hook := &failHookRecorder{}
	r.AddHook(hook)

	_, err := r.Invoke(context.Background(), RoleFastScannerAndGuard, AIRouterRequest{Base: hermesBase})
	var all *AllModelsFailedError
	if !errors.Is(err, ErrAllModelsFailed) || !errors.As(err, &all) {
		t.Fatalf("expected ErrAllModelsFailed, got %v", err)
	}
	if all.Role != RoleFastScannerAndGuard || len(all.Attempts) != 3 {
		t.Fatalf("failure detail %+v", all)
	}
	if len(hook.failed) != 1 || hook.failed[0].Role != RoleFastScannerAndGuard {
		t.Fatalf("fail hook calls: %d", len(hook.failed))
	}
	for _, m := range []string{ModelGemini4Hydrogen, ModelGemini4Neon, ModelGemini4Carbon} {
		if r.statusOf(m, *now).Status != ModelStatusQuotaPaused {
			t.Fatalf("%s must be paused", m)
		}
	}

	// All paused: no model is tried (no fallback to a limited provider); the caller holds. The
	// attempts are reported as skipped with the quota kind.
	*now = now.Add(time.Minute)
	rt.mu.Lock()
	rt.calls = nil
	rt.fn = nil
	rt.mu.Unlock()
	_, err = r.Invoke(context.Background(), RoleFastScannerAndGuard, AIRouterRequest{Base: hermesBase})
	if !errors.Is(err, ErrAllModelsFailed) || !errors.As(err, &all) {
		t.Fatalf("expected ErrAllModelsFailed while every model is paused, got %v", err)
	}
	if len(all.Attempts) != 3 || all.Attempts[0].Outcome != AttemptSkipped || all.Attempts[0].ErrorKind != ErrKindQuota {
		t.Fatalf("paused chain must report skipped quota attempts: %+v", all.Attempts)
	}
	if len(rt.calls) != 0 {
		t.Fatalf("a paused chain must make no runtime call, got %d", len(rt.calls))
	}

	// Test Call (IgnorePause) still makes the real call so the owner can probe a limited model.
	res, err := r.Invoke(context.Background(), RoleFastScannerAndGuard, AIRouterRequest{Base: hermesBase, IgnorePause: true})
	if err != nil || res.Model != ModelGemini4Hydrogen {
		t.Fatalf("IgnorePause must probe the paused model, got %+v %v", res, err)
	}

	// After the pause window the model serves again.
	*now = now.Add(RouterPauseDuration + time.Minute)
	if _, err := r.Invoke(context.Background(), RoleFastScannerAndGuard, AIRouterRequest{Base: hermesBase}); err != nil {
		t.Fatalf("pause must expire: %v", err)
	}
}
