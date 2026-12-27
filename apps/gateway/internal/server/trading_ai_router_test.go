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

	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

func TestTradingAIRouterSingleModelUsesHermesDefault(t *testing.T) {
	h := newHarness(t)
	access := h.onboard()
	hdr := bearer(access)

	type seen struct {
		Model    string
		Provider string
		Effort   string
	}
	var mu sync.Mutex
	var calls []seen
	var quota bool
	hermesUp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/v1/chat/completions") {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"data":[{"id":"hermes-default"}]}`))
			return
		}
		var body struct {
			Model        string         `json:"model"`
			Provider     string         `json:"provider"`
			ModelOptions map[string]any `json:"model_options"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		eff, _ := body.ModelOptions["reasoning_effort"].(string)
		mu.Lock()
		calls = append(calls, seen{body.Model, body.Provider, eff})
		q := quota
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		if q {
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
	})
	if err != nil {
		t.Fatal(err)
	}
	// A stale model override from an old client must be ignored: Hermes keeps its own default model.
	if res := h.do("PUT", "/v1/trading/ai/config", map[string]any{"mode": "hermes", "hermesProfileId": prof.ID, "hermesModel": "gemini-4-neon", "hermesProvider": "antigravity"}, hdr); res.status != http.StatusOK ||
		!strings.Contains(string(res.body), "Hermes: Router Desk (hermes-default)") || strings.Contains(string(res.body), "gemini-4-neon") {
		t.Fatalf("PUT ai config %d %s", res.status, res.body)
	}

	advise := func(body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/internal/trading/ai/advise", bytes.NewBufferString(body))
		rec := httptest.NewRecorder()
		h.fromEngine(rec, req)
		return rec
	}

	for _, role := range []string{"", "session_gameplan_and_flip", "deep_audit_and_reeval", "whatsapp_message_composer"} {
		rec := advise(`{"systemPrompt":"sys","userPayload":"{}","taskRole":"` + role + `"}`)
		var adv internalAIAdviseResponse
		if rec.Code != http.StatusOK || json.Unmarshal(rec.Body.Bytes(), &adv) != nil {
			t.Fatalf("advise %q %d %s", role, rec.Code, rec.Body.String())
		}
		if adv.ModelName != "hermes-default" || adv.FallbackUsed || len(adv.Attempts) != 1 || adv.RouterModel != tradingx.ModelHermesDefault || adv.EngineType != "hermes" {
			t.Fatalf("advise %q meta %+v", role, adv)
		}
	}
	mu.Lock()
	for _, c := range calls {
		if c.Model != "hermes-default" || c.Provider != "" || c.Effort != "low" {
			mu.Unlock()
			t.Fatalf("Hermes must resolve to the profile default model, no override, capped effort: %+v", c)
		}
	}
	mu.Unlock()
	if rec := advise(`{"systemPrompt":"sys","userPayload":"{}","taskRole":"bogus"}`); rec.Code != http.StatusBadRequest {
		t.Fatalf("unknown role must 400, got %d", rec.Code)
	}

	// Config: single catalog entry, timeout edits ok, any other model rejected.
	get := h.do("GET", "/v1/trading/ai-router/config", nil, hdr)
	var cfgResp tradingAIRouterConfigResponse
	if get.status != http.StatusOK || json.Unmarshal(get.body, &cfgResp) != nil || len(cfgResp.Catalog) != 1 || len(cfgResp.Presets) != 1 || len(cfgResp.Roles) != 6 {
		t.Fatalf("GET router %d %s", get.status, get.body)
	}
	if res := h.do("PUT", "/v1/trading/ai-router/config", map[string]any{"preset": "optimal_antigravity"}, hdr); res.status != http.StatusBadRequest {
		t.Fatalf("unknown preset must be 400, got %d", res.status)
	}
	if res := h.do("PUT", "/v1/trading/ai-router/config", map[string]any{"roles": map[string]any{
		"fast_scanner_and_guard": map[string]any{"primaryModel": "gemini-4-neon", "timeoutSeconds": 10},
	}}, hdr); res.status != http.StatusBadRequest {
		t.Fatalf("multi-model role must be 400, got %d %s", res.status, res.body)
	}
	if res := h.do("PUT", "/v1/trading/ai-router/config", map[string]any{"roles": map[string]any{
		"fast_scanner_and_guard": map[string]any{"primaryModel": "hermes_default", "timeoutSeconds": 33},
	}}, hdr); res.status != http.StatusOK || !strings.Contains(string(res.body), `"timeoutSeconds":33`) || !strings.Contains(string(res.body), `"configured":true`) {
		t.Fatalf("timeout edit %d %s", res.status, res.body)
	}
	if res := h.do("PUT", "/v1/trading/ai-router/config", map[string]any{
		"revision": 999,
		"roles":    map[string]any{"fast_scanner_and_guard": map[string]any{"primaryModel": "hermes_default", "timeoutSeconds": 40}},
	}, hdr); res.status != http.StatusConflict {
		t.Fatalf("stale revision must 409, got %d %s", res.status, res.body)
	}

	// Test ping works, then a Hermes 429 pauses the single model and holds both advise and live chat.
	if test := h.do("POST", "/v1/trading/ai-router/test", map[string]any{"role": "fast_scanner_and_guard"}, hdr); test.status != http.StatusOK || !strings.Contains(string(test.body), `"ok":true`) {
		t.Fatalf("router test %d %s", test.status, test.body)
	}
	mu.Lock()
	quota = true
	mu.Unlock()
	rec := advise(`{"systemPrompt":"sys","userPayload":"{}","taskRole":"fast_scanner_and_guard"}`)
	if rec.Code != http.StatusBadGateway || !strings.Contains(rec.Body.String(), `"holdState":true`) || rec.Header().Get("X-Trading-AI-Hold") != "1" {
		t.Fatalf("quota advise %d %s", rec.Code, rec.Body.String())
	}
	mu.Lock()
	n := len(calls)
	mu.Unlock()
	if rec := advise(`{"systemPrompt":"sys","userPayload":"{}"}`); rec.Code != http.StatusBadGateway || rec.Header().Get("X-Trading-AI-Hold") != "1" {
		t.Fatalf("paused advise %d", rec.Code)
	}
	chatReq := httptest.NewRequest(http.MethodPost, "/internal/trading/ai/chat/stream", bytes.NewBufferString(`{"systemPrompt":"sys","messages":[{"role":"user","content":"hi"}]}`))
	chatRec := httptest.NewRecorder()
	h.fromEngine(chatRec, chatReq)
	if chatRec.Code != http.StatusBadGateway || chatRec.Header().Get("X-Trading-AI-Hold") != "1" {
		t.Fatalf("paused live chat must 502 with hold header, got %d %s", chatRec.Code, chatRec.Body.String())
	}
	mu.Lock()
	if len(calls) != n {
		mu.Unlock()
		t.Fatal("a quota-paused router must not call Hermes")
	}
	quota = false
	mu.Unlock()
	reset := h.do("POST", "/v1/trading/ai-router/reset-quota", map[string]any{}, hdr)
	if reset.status != http.StatusOK || !strings.Contains(string(reset.body), `"reset":1`) {
		t.Fatalf("reset %d %s", reset.status, reset.body)
	}
	if rec := advise(`{"systemPrompt":"sys","userPayload":"{}"}`); rec.Code != http.StatusOK {
		t.Fatalf("after reset %d %s", rec.Code, rec.Body.String())
	}
	if res := h.do("PUT", "/v1/trading/ai-router/config", map[string]any{"useLegacy": true}, hdr); res.status != http.StatusOK || !strings.Contains(string(res.body), `"configured":false`) {
		t.Fatalf("useLegacy %d %s", res.status, res.body)
	}
}

func TestTradingHermesModelsListsAllAdvertised(t *testing.T) {
	h := newHarness(t)
	access := h.onboard()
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
		AllowPrivate: true, IsDefault: true,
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
	h := newHarness(t)
	access := h.onboard()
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
		Name: "Desk", Slug: "desk", BaseURL: a.URL, APIKey: "k1", AllowPrivate: true, IsDefault: true,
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
