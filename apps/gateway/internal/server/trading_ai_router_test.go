package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

func TestTradingAIRouterAdviseWithTaskRole(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)

	type seen struct {
		Model  string
		Effort string
	}
	var mu sync.Mutex
	var calls []seen
	hermesUp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/v1/chat/completions") {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"data":[{"id":"hermes-default"}]}`))
			return
		}
		var body struct {
			Model        string         `json:"model"`
			ModelOptions map[string]any `json:"model_options"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		eff, _ := body.ModelOptions["reasoning_effort"].(string)
		mu.Lock()
		calls = append(calls, seen{body.Model, eff})
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		if body.Model == "gemini-4-hydrogen" {
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = w.Write([]byte(`{"error":{"message":"quota exhausted"}}`))
			return
		}
		_, _ = w.Write([]byte(`{"id":"c1","model":"` + body.Model + `","choices":[{"message":{"role":"assistant","content":"OK"}}]}`))
	}))
	defer hermesUp.Close()
	prof, err := h.wired.HermesSvc.Save(context.Background(), hermesx.Spec{
		Name: "Router Desk", Slug: "router-desk", BaseURL: hermesUp.URL, APIKey: "hermes-secret",
		AllowPrivate: true, DefaultModel: "hermes-default", IsDefault: true,
		Modules: []string{hermesx.ModuleTrading},
	})
	if err != nil {
		t.Fatal(err)
	}
	if res := h.do("PUT", "/v1/trading/ai/config", map[string]any{"mode": "hermes", "hermesProfileId": prof.ID}, hdr); res.status != http.StatusOK {
		t.Fatalf("PUT ai config %d %s", res.status, res.body)
	}

	advise := func(body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/internal/trading/ai/advise", bytes.NewBufferString(body))
		rec := httptest.NewRecorder()
		h.wired.TradingEgressProxy.ServeHTTP(rec, req)
		return rec
	}

	// Backward compat: no router config -> legacy single model, default role.
	rec := advise(`{"systemPrompt":"sys","userPayload":"{}"}`)
	var legacy internalAIAdviseResponse
	if rec.Code != http.StatusOK || json.Unmarshal(rec.Body.Bytes(), &legacy) != nil {
		t.Fatalf("legacy advise %d %s", rec.Code, rec.Body.String())
	}
	if legacy.Role != "fast_scanner_and_guard" || legacy.ModelName != "hermes-default" || legacy.FallbackUsed || len(legacy.Attempts) != 1 || calls[0].Effort != "low" {
		t.Fatalf("legacy advise meta %+v calls=%+v", legacy, calls)
	}

	// Unknown preset / bad effort rejected; preset applied.
	if res := h.do("PUT", "/v1/trading/ai-router/config", map[string]any{"preset": "nope"}, hdr); res.status != http.StatusBadRequest {
		t.Fatalf("expected 400 for unknown preset, got %d", res.status)
	}
	if res := h.do("PUT", "/v1/trading/ai-router/config", map[string]any{"preset": "optimal_antigravity"}, hdr); res.status != http.StatusOK || !strings.Contains(string(res.body), `"preset":"optimal_antigravity"`) {
		t.Fatalf("PUT preset %d %s", res.status, res.body)
	}

	// Role 5: Hydrogen 429 -> Neon low.
	rec = advise(`{"systemPrompt":"sys","userPayload":"{}","taskRole":"backtrade_replay_agent"}`)
	var adv internalAIAdviseResponse
	if rec.Code != http.StatusOK || json.Unmarshal(rec.Body.Bytes(), &adv) != nil {
		t.Fatalf("router advise %d %s", rec.Code, rec.Body.String())
	}
	if adv.Role != "backtrade_replay_agent" || adv.ModelName != "gemini-4-neon" || adv.Effort != "low" || !adv.FallbackUsed ||
		len(adv.Attempts) != 2 || adv.Attempts[0].Reason != "quota" || adv.EngineType != "hermes" {
		t.Fatalf("router advise meta %+v", adv)
	}
	mu.Lock()
	last := calls[len(calls)-1]
	mu.Unlock()
	if last.Model != "gemini-4-neon" || last.Effort != "low" {
		t.Fatalf("model/effort not forwarded: %+v", last)
	}

	// Claude "thinking" maps to reasoning_effort=high on the OpenAI-compatible path.
	rec = advise(`{"systemPrompt":"sys","userPayload":"{}","taskRole":"deep_audit_and_reeval"}`)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"effort":"thinking"`) {
		t.Fatalf("deep audit %d %s", rec.Code, rec.Body.String())
	}
	mu.Lock()
	last = calls[len(calls)-1]
	mu.Unlock()
	if last.Model != "claude-sonnet-5-5-thinking" || last.Effort != "high" {
		t.Fatalf("claude call %+v", last)
	}

	if rec := advise(`{"systemPrompt":"sys","userPayload":"{}","taskRole":"bogus"}`); rec.Code != http.StatusBadRequest {
		t.Fatalf("unknown role must 400, got %d", rec.Code)
	}

	// GET exposes catalog, statuses (hydrogen paused) and Indonesian switch events.
	get := h.do("GET", "/v1/trading/ai-router/config", nil, hdr)
	var cfgResp tradingAIRouterConfigResponse
	if get.status != http.StatusOK || json.Unmarshal(get.body, &cfgResp) != nil {
		t.Fatalf("GET router %d %s", get.status, get.body)
	}
	if len(cfgResp.Catalog) != 6 || len(cfgResp.Presets) != 4 || len(cfgResp.Roles) != 6 || len(cfgResp.Events) == 0 ||
		!strings.Contains(cfgResp.Events[0].Message, "Router AI mengalihkan Backtrade Replay dari Gemini 4 Hydrogen ke Gemini 4 Neon (low)") {
		t.Fatalf("GET router payload %+v", cfgResp.Events)
	}
	paused := false
	for _, s := range cfgResp.Statuses {
		if s.Model == "gemini-4-hydrogen" && s.Status == "QUOTA_PAUSED" {
			paused = true
		}
	}
	if !paused {
		t.Fatalf("hydrogen should be paused: %+v", cfgResp.Statuses)
	}

	// Test ping uses the fallback while hydrogen is paused; reset-quota restores READY.
	test := h.do("POST", "/v1/trading/ai-router/test", map[string]any{"role": "fast_scanner_and_guard"}, hdr)
	if test.status != http.StatusOK || !strings.Contains(string(test.body), `"ok":true`) || !strings.Contains(string(test.body), `"model":"gemini-4-neon"`) {
		t.Fatalf("router test %d %s", test.status, test.body)
	}
	reset := h.do("POST", "/v1/trading/ai-router/reset-quota", map[string]any{"model": "gemini-4-hydrogen"}, hdr)
	if reset.status != http.StatusOK || !strings.Contains(string(reset.body), `"reset":1`) {
		t.Fatalf("reset %d %s", reset.status, reset.body)
	}

	// All models fail -> 502 with holdState.
	if res := h.do("PUT", "/v1/trading/ai-router/config", map[string]any{"roles": map[string]any{
		"fast_scanner_and_guard":    map[string]any{"primaryModel": "gemini-4-hydrogen", "primaryEffort": "low", "timeoutSeconds": 10},
		"session_gameplan_and_flip": map[string]any{"primaryModel": "gemini-4-neon", "primaryEffort": "high", "timeoutSeconds": 10},
		"deep_audit_and_reeval":     map[string]any{"primaryModel": "gemini-4-neon", "primaryEffort": "xhigh", "timeoutSeconds": 10},
		"daily_research_journal":    map[string]any{"primaryModel": "gemini-4-neon", "primaryEffort": "xhigh", "timeoutSeconds": 10},
		"backtrade_replay_agent":    map[string]any{"primaryModel": "gemini-4-neon", "primaryEffort": "low", "timeoutSeconds": 10},
		"whatsapp_message_composer": map[string]any{"primaryModel": "gemini-4-carbon", "primaryEffort": "xhigh", "timeoutSeconds": 4},
	}}, hdr); res.status != http.StatusBadRequest || !strings.Contains(string(res.body), "not supported") {
		t.Fatalf("carbon xhigh must be rejected: %d %s", res.status, res.body)
	}
	if res := h.do("PUT", "/v1/trading/ai-router/config", map[string]any{"roles": map[string]any{
		"fast_scanner_and_guard":    map[string]any{"primaryModel": "gemini-4-hydrogen", "primaryEffort": "low", "timeoutSeconds": 10},
		"session_gameplan_and_flip": map[string]any{"primaryModel": "gemini-4-neon", "primaryEffort": "high", "timeoutSeconds": 10},
		"deep_audit_and_reeval":     map[string]any{"primaryModel": "gemini-4-neon", "primaryEffort": "xhigh", "timeoutSeconds": 10},
		"daily_research_journal":    map[string]any{"primaryModel": "gemini-4-neon", "primaryEffort": "xhigh", "timeoutSeconds": 10},
		"backtrade_replay_agent":    map[string]any{"primaryModel": "gemini-4-neon", "primaryEffort": "low", "timeoutSeconds": 10},
		"whatsapp_message_composer": map[string]any{"primaryModel": "gemini-4-hydrogen", "primaryEffort": "low", "timeoutSeconds": 4},
	}}, hdr); res.status != http.StatusOK || !strings.Contains(string(res.body), `"preset":"custom"`) {
		t.Fatalf("PUT custom roles %d %s", res.status, res.body)
	}
	rec = advise(`{"systemPrompt":"sys","userPayload":"{}","taskRole":"fast_scanner_and_guard"}`)
	if rec.Code != http.StatusBadGateway || !strings.Contains(rec.Body.String(), `"holdState":true`) || rec.Header().Get("X-Trading-AI-Hold") != "1" {
		t.Fatalf("all-fail advise %d %s", rec.Code, rec.Body.String())
	}

	// useLegacy returns to the single AIConfig.
	if res := h.do("PUT", "/v1/trading/ai-router/config", map[string]any{"useLegacy": true}, hdr); res.status != http.StatusOK || !strings.Contains(string(res.body), `"configured":false`) {
		t.Fatalf("useLegacy %d %s", res.status, res.body)
	}
}

func TestTradingHermesModelsListsAllAdvertised(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)

	var opts []map[string]any
	for p := 0; p < 5; p++ {
		var models []map[string]any
		for m := 0; m < 8; m++ {
			models = append(models, map[string]any{"id": "m" + strings.Repeat("x", p) + string(rune('a'+m))})
		}
		opts = append(opts, map[string]any{"slug": "prov" + string(rune('a'+p)), "label": "Prov", "models": models})
	}
	optsBody, _ := json.Marshal(map[string]any{"providers": opts})
	hermesUp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case strings.HasSuffix(r.URL.Path, "/api/model/options"):
			_, _ = w.Write(optsBody)
		case strings.HasSuffix(r.URL.Path, "/v1/models"):
			_, _ = w.Write([]byte(`{"data":[{"id":"extra-only-v1"}]}`))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer hermesUp.Close()
	prof, err := h.wired.HermesSvc.Save(context.Background(), hermesx.Spec{
		Name: "Many Models", Slug: "many-models", BaseURL: hermesUp.URL, APIKey: "hermes-secret",
		AllowPrivate: true, IsDefault: true, Modules: []string{hermesx.ModuleTrading},
	})
	if err != nil {
		t.Fatal(err)
	}
	if res := h.do("PUT", "/v1/trading/ai/config", map[string]any{"mode": "hermes", "hermesProfileId": prof.ID}, hdr); res.status != http.StatusOK {
		t.Fatalf("PUT ai config %d %s", res.status, res.body)
	}
	res := h.do("GET", "/v1/trading/ai-router/hermes-models", nil, hdr)
	if res.status != http.StatusOK {
		t.Fatalf("hermes-models %d %s", res.status, res.body)
	}
	var out struct {
		Available bool                 `json:"available"`
		Models    []hermesx.ModelEntry `json:"models"`
	}
	if err := json.Unmarshal(res.body, &out); err != nil || !out.Available {
		t.Fatalf("decode %v %s", err, res.body)
	}
	if len(out.Models) != 41 {
		t.Fatalf("expected 40 provider models + 1 v1-only model, got %d", len(out.Models))
	}
	if strings.Contains(string(res.body), "hermes-secret") {
		t.Fatal("api key leaked")
	}
	// The profile models endpoint itself must carry the v1-only model too.
	full := h.do("GET", "/v1/hermes/profiles/"+prof.ID+"/models", nil, hdr)
	if full.status != http.StatusOK || !strings.Contains(string(full.body), "extra-only-v1") {
		t.Fatalf("profile models %d %s", full.status, full.body)
	}
}

func TestTradingHermesModelsMergesAllProfiles(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)

	serve := func(body string) *httptest.Server {
		return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			if strings.HasSuffix(r.URL.Path, "/api/model/options") {
				_, _ = w.Write([]byte(body))
				return
			}
			w.WriteHeader(http.StatusNotFound)
		}))
	}
	a := serve(`{"providers":[{"slug":"anthropic","label":"Anthropic","models":["claude-x"]}]}`)
	defer a.Close()
	b := serve(`{"providers":[{"slug":"anthropic","label":"Anthropic","models":["claude-x"]},{"slug":"antigravity","label":"Antigravity (agy CLI)","models":["gemini-4-neon","gemini-4-carbon"]}]}`)
	defer b.Close()
	pa, err := h.wired.HermesSvc.Save(context.Background(), hermesx.Spec{
		Name: "Desk", Slug: "desk", BaseURL: a.URL, APIKey: "k1", AllowPrivate: true, IsDefault: true, Modules: []string{hermesx.ModuleTrading},
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := h.wired.HermesSvc.Save(context.Background(), hermesx.Spec{
		Name: "Agy", Slug: "agy", BaseURL: b.URL, APIKey: "k2", AllowPrivate: true,
	}); err != nil {
		t.Fatal(err)
	}
	if res := h.do("PUT", "/v1/trading/ai/config", map[string]any{"mode": "hermes", "hermesProfileId": pa.ID}, hdr); res.status != http.StatusOK {
		t.Fatalf("PUT ai config %d %s", res.status, res.body)
	}
	res := h.do("GET", "/v1/trading/ai-router/hermes-models", nil, hdr)
	var out struct {
		Available bool                 `json:"available"`
		Profile   string               `json:"profile"`
		Models    []hermesx.ModelEntry `json:"models"`
	}
	if err := json.Unmarshal(res.body, &out); err != nil || !out.Available {
		t.Fatalf("decode %v %s", err, res.body)
	}
	if out.Profile != "Desk" || len(out.Models) != 3 {
		t.Fatalf("expected 3 merged models (shared one once) under Desk, got %d %s", len(out.Models), res.body)
	}
	one := h.do("GET", "/v1/trading/ai-router/hermes-models?profile="+pa.ID, nil, hdr)
	if !strings.Contains(string(one.body), "claude-x") || strings.Contains(string(one.body), "gemini-4-neon") {
		t.Fatalf("explicit profile must stay scoped: %s", one.body)
	}
}

// Reproduces the reported failure and the fix. A Hermes whose chat endpoint hangs up when a model
// arrives without a provider (so the profile's own default provider serves it) answers fine when
// the model carries "anthropic". The router must send the provider, say what it used, report the
// real latency and error, and separate a dead agent from a path that is simply not served.
func TestTradingAIRouterClaudeViaAnthropicProviderAndHonestTestCall(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)

	type seen struct{ Model, Provider string }
	var mu sync.Mutex
	var calls []seen
	hermesUp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case strings.HasSuffix(r.URL.Path, "/api/model/options"):
			_, _ = w.Write([]byte(`{"providers":[
				{"slug":"anthropic","label":"Anthropic","authenticated":true,"configured":true,"models":["claude-sonnet-5-5"]},
				{"slug":"antigravity-subscription-directsdk","label":"Antigravity","authenticated":false,"configured":false,"models":[]}]}`))
		case strings.HasSuffix(r.URL.Path, "/v1/models"):
			_, _ = w.Write([]byte(`{"data":[{"id":"hermes-default"}]}`))
		case strings.HasSuffix(r.URL.Path, "/v1/chat/completions"):
			var body struct {
				Model    string `json:"model"`
				Provider string `json:"provider"`
			}
			_ = json.NewDecoder(r.Body).Decode(&body)
			mu.Lock()
			calls = append(calls, seen{body.Model, body.Provider})
			mu.Unlock()
			time.Sleep(25 * time.Millisecond)
			switch body.Provider {
			case "anthropic":
				_, _ = w.Write([]byte(`{"id":"c1","model":"` + body.Model + `","choices":[{"message":{"role":"assistant","content":"OK"}}]}`))
			case "antigravity-subscription-directsdk":
				w.WriteHeader(http.StatusTooManyRequests)
				_, _ = w.Write([]byte(`{"error":{"message":"usage limit reached"}}`))
			default:
				// No provider: hang up without any HTTP response, like the reported failure.
				hj, _ := w.(http.Hijacker)
				c, _, _ := hj.Hijack()
				_ = c.Close()
			}
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer hermesUp.Close()
	prof, err := h.wired.HermesSvc.Save(context.Background(), hermesx.Spec{
		Name: "Desk", Slug: "desk", BaseURL: hermesUp.URL, APIKey: "hermes-secret",
		AllowPrivate: true, DefaultModel: "hermes-default", IsDefault: true, Modules: []string{hermesx.ModuleTrading},
	})
	if err != nil {
		t.Fatal(err)
	}
	if res := h.do("PUT", "/v1/trading/ai/config", map[string]any{"mode": "hermes", "hermesProfileId": prof.ID}, hdr); res.status != http.StatusOK {
		t.Fatalf("PUT ai config %d %s", res.status, res.body)
	}

	type testResp struct {
		OK        bool   `json:"ok"`
		LatencyMs int64  `json:"latencyMs"`
		Provider  string `json:"provider"`
		Profile   string `json:"profile"`
		ProfileID string `json:"profileId"`
		ErrorKind string `json:"errorKind"`
		Error     string `json:"error"`
		Probe     *struct {
			Reachable bool `json:"reachable"`
		} `json:"probe"`
	}
	runTest := func(role string) testResp {
		res := h.do("POST", "/v1/trading/ai-router/test", map[string]any{"role": role}, hdr)
		var out testResp
		if res.status != http.StatusOK || json.Unmarshal(res.body, &out) != nil {
			t.Fatalf("test %s: %d %s", role, res.status, res.body)
		}
		if strings.Contains(string(res.body), "hermes-secret") {
			t.Fatal("api key leaked")
		}
		return out
	}

	// Preset claude_only: every role works through the Anthropic provider with a real latency.
	if res := h.do("PUT", "/v1/trading/ai-router/config", map[string]any{"preset": "claude_only"}, hdr); res.status != http.StatusOK {
		t.Fatalf("PUT claude_only %d %s", res.status, res.body)
	}
	// The legacy hermesModel block is not the active model once a preset is active.
	if res := h.do("PUT", "/v1/trading/ai/config", map[string]any{"mode": "hermes", "hermesProfileId": prof.ID, "hermesProvider": "antigravity-subscription-directsdk", "hermesModel": "gemini-4-hydrogen"}, hdr); res.status != http.StatusOK {
		t.Fatalf("PUT legacy block %d %s", res.status, res.body)
	}
	aic := h.do("GET", "/v1/trading/ai/config", nil, hdr)
	if !strings.Contains(string(aic.body), "Router AI: Claude Only") || strings.Contains(string(aic.body), `"activeSummary":"Hermes: Desk (gemini-4-hydrogen)"`) {
		t.Fatalf("active summary must show the router preset, not the legacy block: %s", aic.body)
	}
	for _, role := range []string{
		"fast_scanner_and_guard", "session_gameplan_and_flip", "deep_audit_and_reeval",
		"daily_research_journal", "backtrade_replay_agent", "whatsapp_message_composer",
	} {
		out := runTest(role)
		if !out.OK || out.Provider != "anthropic" || out.Profile != "Desk" || out.LatencyMs < 20 {
			t.Fatalf("%s: %+v", role, out)
		}
	}
	mu.Lock()
	for _, c := range calls {
		if c.Provider != "anthropic" || c.Model != "claude-sonnet-5-5" {
			t.Fatalf("claude_only must always send provider+model, got %+v", c)
		}
	}
	calls = nil
	mu.Unlock()

	// A bare "claude-sonnet-5-5" slot (the reported config) is resolved against the catalog on save,
	// so Hermes receives provider=anthropic instead of falling back to its default provider.
	roles := map[string]any{}
	for _, role := range []string{
		"fast_scanner_and_guard", "session_gameplan_and_flip", "deep_audit_and_reeval",
		"daily_research_journal", "backtrade_replay_agent", "whatsapp_message_composer",
	} {
		roles[role] = map[string]any{"primaryModel": "custom:claude-sonnet-5-5", "primaryEffort": "medium", "timeoutSeconds": 30}
	}
	put := h.do("PUT", "/v1/trading/ai-router/config", map[string]any{"roles": roles}, hdr)
	if put.status != http.StatusOK || !strings.Contains(string(put.body), `"primaryProvider":"anthropic"`) {
		t.Fatalf("bare id must resolve to provider anthropic: %d %s", put.status, put.body)
	}
	if out := runTest("fast_scanner_and_guard"); !out.OK || out.Provider != "anthropic" {
		t.Fatalf("resolved bare id: %+v", out)
	}

	// A model Hermes cannot serve (no provider, hang up): the failure is reported honestly.
	roles["fast_scanner_and_guard"] = map[string]any{"primaryModel": "custom:mystery-model", "primaryEffort": "default", "timeoutSeconds": 30}
	if res := h.do("PUT", "/v1/trading/ai-router/config", map[string]any{"roles": roles}, hdr); res.status != http.StatusOK {
		t.Fatalf("PUT mystery %d %s", res.status, res.body)
	}
	bad := runTest("fast_scanner_and_guard")
	if bad.OK || bad.LatencyMs < 20 || bad.ErrorKind != "network" || !strings.Contains(bad.Error, "hermes agent unavailable") {
		t.Fatalf("failure must carry real latency, raw error and kind: %+v", bad)
	}
	if bad.Probe == nil || !bad.Probe.Reachable {
		t.Fatalf("probe must show the agent is alive (only this path is not served): %+v", bad.Probe)
	}

	// Antigravity provider on its limit reads as quota, not as a config or network problem.
	roles["fast_scanner_and_guard"] = map[string]any{"primaryModel": "custom:gemini-4-neon", "primaryEffort": "default", "primaryProvider": "antigravity-subscription-directsdk", "timeoutSeconds": 30}
	if res := h.do("PUT", "/v1/trading/ai-router/config", map[string]any{"roles": roles}, hdr); res.status != http.StatusOK {
		t.Fatalf("PUT agy %d %s", res.status, res.body)
	}
	lim := runTest("fast_scanner_and_guard")
	if lim.OK || lim.ErrorKind != "quota" {
		t.Fatalf("limit must read as quota: %+v", lim)
	}

	// The limited provider is paused: the autopilot advise call holds (502 + hold header, so the
	// engine opens no new entry) and no call reaches Hermes while the pause lasts.
	mu.Lock()
	before := len(calls)
	mu.Unlock()
	areq := httptest.NewRequest(http.MethodPost, "/internal/trading/ai/advise", bytes.NewBufferString(`{"systemPrompt":"sys","userPayload":"{}","taskRole":"fast_scanner_and_guard"}`))
	arec := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(arec, areq)
	if arec.Code != http.StatusBadGateway || arec.Header().Get("X-Trading-AI-Hold") != "1" || !strings.Contains(arec.Body.String(), "all_models_failed") {
		t.Fatalf("limited chain must hold: %d %s", arec.Code, arec.Body.String())
	}
	mu.Lock()
	if len(calls) != before {
		t.Fatalf("a paused provider must not be called, calls %d -> %d", before, len(calls))
	}
	mu.Unlock()

	// Manual model validation: provider/model resolves, an unlisted model is accepted with a hint,
	// a provider that is not logged in is called out, a malformed id is the only rejection.
	val := func(model string) (int, map[string]any) {
		res := h.do("POST", "/v1/trading/ai-router/validate-model", map[string]any{"model": model}, hdr)
		var out map[string]any
		_ = json.Unmarshal(res.body, &out)
		return res.status, out
	}
	st, v := val("anthropic/claude-sonnet-5-5")
	rv, _ := v["resolved"].(map[string]any)
	if st != http.StatusOK || rv["provider"] != "anthropic" || rv["model"] != "claude-sonnet-5-5" || rv["known"] != true {
		t.Fatalf("validate known: %d %v", st, v)
	}
	st, v = val("anthropic/claude-sonnet-9-9")
	rv, _ = v["resolved"].(map[string]any)
	if st != http.StatusOK || rv["known"] != false || rv["message"] == "" {
		t.Fatalf("validate unlisted: %d %v", st, v)
	}
	st, v = val("antigravity-subscription-directsdk/gemini-4-neon")
	rv, _ = v["resolved"].(map[string]any)
	if st != http.StatusOK || rv["configured"] != false || rv["message"] == "" {
		t.Fatalf("validate unconfigured provider: %d %v", st, v)
	}
	if st, _ := val("bad id!"); st != http.StatusBadRequest {
		t.Fatalf("malformed id must be 400, got %d", st)
	}
}

func TestResolveRouterPutPartialRoles(t *testing.T) {
	current := tradingx.LegacyRouterConfig()
	var roleID string
	for id := range current.Roles {
		roleID = id
		break
	}
	// Only one role, with every field empty: all roles and values come from the current config.
	got, err := resolveRouterPut(tradingAIRouterPutRequest{Roles: map[string]tradingx.AIRoleRoute{roleID: {}}}, current)
	if err != nil {
		t.Fatalf("partial roles must be accepted: %v", err)
	}
	if len(got.Roles) != len(current.Roles) || got.Roles[roleID].PrimaryModel != current.Roles[roleID].PrimaryModel ||
		got.Roles[roleID].TimeoutSeconds != current.Roles[roleID].TimeoutSeconds {
		t.Fatalf("defaults not kept: %+v", got.Roles[roleID])
	}
	// A value that is sent stays strictly validated.
	if _, err := resolveRouterPut(tradingAIRouterPutRequest{Roles: map[string]tradingx.AIRoleRoute{roleID: {TimeoutSeconds: 99999}}}, current); err == nil {
		t.Fatal("out-of-range timeout must still be rejected")
	}
}
