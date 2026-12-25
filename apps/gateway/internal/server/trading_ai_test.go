package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/monitor"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx/sshtest"
)

func TestTradingAIConfigHermesAndCLIEndpoints(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)

	// Fake Hermes server for profile test + completion + SSE stream
	hermesUp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.HasSuffix(r.URL.Path, "/v1/models"):
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"data":[{"id":"hermes-trading"}]}`))
		case strings.HasSuffix(r.URL.Path, "/v1/capabilities"):
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"model":"hermes-trading","features":{"chat_completions":true}}`))
		case strings.HasSuffix(r.URL.Path, "/health"):
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"status":"ok","platform":"hermes-agent"}`))
		case strings.HasSuffix(r.URL.Path, "/v1/chat/completions"):
			var body struct {
				Stream bool `json:"stream"`
			}
			_ = json.NewDecoder(r.Body).Decode(&body)
			if body.Stream {
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = w.Write([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"XAU bullish\"}}]}\n\ndata: [DONE]\n\n"))
				return
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"id":"c1","model":"hermes-trading","usage":{"prompt_tokens":80,"completion_tokens":20,"total_tokens":100},"choices":[{"message":{"role":"assistant","content":"{\"decision\":\"APPROVE\",\"side\":\"buy\",\"lot\":\"0.01\",\"stopLoss\":\"3590.00\",\"rationale\":\"ok\"}"}}]}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer hermesUp.Close()

	// Create a Hermes profile WITHOUT trading module first -> must be gated until `trading` is enabled
	prof, err := h.wired.HermesSvc.Save(context.Background(), hermesx.Spec{
		Name:         "Gold Desk",
		Slug:         "gold-desk",
		BaseURL:      hermesUp.URL,
		APIKey:       "hermes-secret-123",
		AllowPrivate: true,
		DefaultModel: "hermes-trading",
		IsDefault:    true,
	})
	if err != nil {
		t.Fatalf("save hermes profile: %v", err)
	}

	// Register a monitored SSH host backed by sshtest
	sshSrv := sshtest.StartT(t, "pw")
	h.wired.SSH.Policy.AllowLoopback = true
	if err := h.wired.Mon.Register(context.Background(), monitor.Config{
		HostID:  "vps-main",
		Label:   "VPS Main",
		Address: sshSrv.Host,
		Hops: []monitor.StoredHop{
			{Address: sshSrv.Host, Port: sshSrv.Port, User: "fatan", Password: "pw", Known: []string{sshSrv.Fingerprint()}},
		},
	}); err != nil {
		t.Fatalf("register monitor host: %v", err)
	}

	// 1. GET /v1/trading/ai/config lists Hermes profiles and monitored SSH hosts
	getRes := h.do("GET", "/v1/trading/ai/config", nil, hdr)
	if getRes.status != http.StatusOK {
		t.Fatalf("GET /v1/trading/ai/config status=%d body=%s", getRes.status, string(getRes.body))
	}
	if !strings.Contains(string(getRes.body), "Gold Desk") || !strings.Contains(string(getRes.body), "VPS Main") {
		t.Fatalf("expected profile and ssh host in config response: %s", string(getRes.body))
	}

	// 2. PUT /v1/trading/ai/config selects Hermes profile -> blocked until `trading` module is granted
	putHermes := h.do("PUT", "/v1/trading/ai/config", map[string]any{
		"mode":            "hermes",
		"hermesProfileId": prof.ID,
		"cliTool":         "antigravity",
	}, hdr)
	if putHermes.status != http.StatusOK {
		t.Fatalf("PUT hermes config status=%d body=%s", putHermes.status, string(putHermes.body))
	}

	deniedTest := h.do("POST", "/v1/trading/ai/test", map[string]any{
		"mode":            "hermes",
		"hermesProfileId": prof.ID,
	}, hdr)
	if deniedTest.status != http.StatusOK || !strings.Contains(string(deniedTest.body), `"ok":false`) {
		t.Fatalf("expected ok:false when trading module not enabled, got status=%d body=%s", deniedTest.status, string(deniedTest.body))
	}

	deniedChat := httptest.NewRequest(http.MethodPost, "/internal/trading/ai/chat/stream", bytes.NewBufferString(`{"systemPrompt":"sys","messages":[{"role":"user","content":"hi"}]}`))
	deniedChatRec := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(deniedChatRec, deniedChat)
	if deniedChatRec.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for Hermes profile without trading module, got %d %s", deniedChatRec.Code, deniedChatRec.Body.String())
	}

	// Grant `trading` module to the Hermes profile
	if _, err := h.wired.HermesSvc.UpdateModules(context.Background(), prof.ID, []string{hermesx.ModuleTrading}); err != nil {
		t.Fatalf("grant trading module: %v", err)
	}

	testHermes := h.do("POST", "/v1/trading/ai/test", map[string]any{
		"mode":            "hermes",
		"hermesProfileId": prof.ID,
	}, hdr)
	if testHermes.status != http.StatusOK || !strings.Contains(string(testHermes.body), `"ok":true`) {
		t.Fatalf("POST test hermes failed: status=%d body=%s", testHermes.status, string(testHermes.body))
	}

	// 3. Internal bridge /internal/trading/ai/advise routes to selected Hermes profile
	advReq := httptest.NewRequest(http.MethodPost, "/internal/trading/ai/advise", bytes.NewBufferString(`{"systemPrompt":"json only","userPayload":"{}"}`))
	advRec := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(advRec, advReq)
	if advRec.Code != http.StatusOK || !strings.Contains(advRec.Body.String(), `"providerLabel":"Hermes: Gold Desk (hermes-trading)"`) {
		t.Fatalf("internal advise failed: status=%d body=%s", advRec.Code, advRec.Body.String())
	}
	var advMeta internalAIAdviseResponse
	if err := json.Unmarshal(advRec.Body.Bytes(), &advMeta); err != nil {
		t.Fatalf("decode advise metadata: %v", err)
	}
	if advMeta.EngineType != "hermes" || advMeta.ModelName != "hermes-trading" || advMeta.LatencyMs < 0 {
		t.Fatalf("unexpected advise metadata: %+v", advMeta)
	}

	var usage struct {
		Total int `json:"total_tokens"`
	}
	if err := json.Unmarshal(advMeta.Usage, &usage); err != nil || usage.Total != 100 {
		t.Fatalf("unexpected advise usage: %s (%v)", advMeta.Usage, err)
	}

	// 4. Internal bridge /internal/trading/ai/chat/stream streams SSE deltas from selected Hermes profile
	chatReq := httptest.NewRequest(http.MethodPost, "/internal/trading/ai/chat/stream", bytes.NewBufferString(`{"systemPrompt":"sys","messages":[{"role":"user","content":"hi"}]}`))
	chatRec := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(chatRec, chatReq)
	if chatRec.Code != http.StatusOK || !strings.Contains(chatRec.Body.String(), "XAU bullish") {
		t.Fatalf("internal chat stream failed: status=%d body=%s", chatRec.Code, chatRec.Body.String())
	}

	// 5. PUT /v1/trading/ai/config switches to CLI mode (Antigravity CLI on registered SSH host)
	putCLI := h.do("PUT", "/v1/trading/ai/config", map[string]any{
		"mode":      "cli",
		"cliHostId": "vps-main",
		"cliTool":   "antigravity",
		"cliModel":  "gemini-2.5-pro",
	}, hdr)
	if putCLI.status != http.StatusOK || !strings.Contains(string(putCLI.body), `"mode":"cli"`) {
		t.Fatalf("PUT cli config failed: status=%d body=%s", putCLI.status, string(putCLI.body))
	}

	// Reject unknown SSH host ID
	badCLI := h.do("PUT", "/v1/trading/ai/config", map[string]any{
		"mode":      "cli",
		"cliHostId": "unknown-host",
		"cliTool":   "claude",
	}, hdr)
	if badCLI.status != http.StatusBadRequest {
		t.Fatalf("expected 400 for unknown SSH host, got %d", badCLI.status)
	}
}

func TestTradingAICLIParityErrorsAndCustomBinaryMatch(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)

	binDir := t.TempDir()
	writeCLI := func(name, script string) {
		t.Helper()
		p := filepath.Join(binDir, name)
		// #nosec G306 -- test fixture script needs owner execute bit
		if err := os.WriteFile(p, []byte(script), 0o700); err != nil {
			t.Fatalf("write script %s: %v", name, err)
		}
	}
	writeCLI("agy", "#!/bin/sh\necho 'agy 1.2.3'\n")
	writeCLI("failcli", "#!/bin/sh\necho 'partial cli stdout'\nexit 2\n")
	writeCLI("okcli", "#!/bin/sh\necho '{\"analysis\":\"Hold\",\"actions\":[]}'\n")
	t.Setenv("PATH", binDir+":"+os.Getenv("PATH"))

	sshSrv := sshtest.StartT(t, "pw")
	h.wired.SSH.Policy.AllowLoopback = true
	if err := h.wired.Mon.Register(context.Background(), monitor.Config{
		HostID:  "vps-cli",
		Label:   "VPS CLI",
		Address: sshSrv.Host,
		Hops: []monitor.StoredHop{
			{Address: sshSrv.Host, Port: sshSrv.Port, User: "fatan", Password: "pw", Known: []string{sshSrv.Fingerprint()}},
		},
	}); err != nil {
		t.Fatalf("register monitor host: %v", err)
	}

	// 1. Custom CLIBinary must not false-positive match default CLITool (`agy` present while `missing-custom-cli` absent)
	if res := h.do("PUT", "/v1/trading/ai/config", map[string]any{
		"mode":      "cli",
		"cliHostId": "vps-cli",
		"cliTool":   "antigravity",
		"cliBinary": "missing-custom-cli",
	}, hdr); res.status != http.StatusOK {
		t.Fatalf("PUT missing custom cli config failed: %d %s", res.status, string(res.body))
	}
	probeRes := h.do("POST", "/v1/trading/ai/test", map[string]any{
		"mode":      "cli",
		"cliHostId": "vps-cli",
		"cliTool":   "antigravity",
		"cliBinary": "missing-custom-cli",
	}, hdr)
	if probeRes.status != http.StatusOK || !strings.Contains(string(probeRes.body), `"ok":false`) || !strings.Contains(string(probeRes.body), "missing-custom-cli") {
		t.Fatalf("expected missing-custom-cli test failure without matching agy, got status=%d body=%s", probeRes.status, string(probeRes.body))
	}

	// 2. Non-zero CLI exit code with partial output MUST fail HTTP 502 on /advise and emit exit notice on /chat/stream
	if res := h.do("PUT", "/v1/trading/ai/config", map[string]any{
		"mode":      "cli",
		"cliHostId": "vps-cli",
		"cliTool":   "custom",
		"cliBinary": "failcli",
		"cliModel":  "fail-model",
	}, hdr); res.status != http.StatusOK {
		t.Fatalf("PUT failcli config failed: %d %s", res.status, string(res.body))
	}
	failAdvReq := httptest.NewRequest(http.MethodPost, "/internal/trading/ai/advise", bytes.NewBufferString(`{"systemPrompt":"sys","userPayload":"{}"}`))
	failAdvRec := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(failAdvRec, failAdvReq)
	if failAdvRec.Code != http.StatusBadGateway || !strings.Contains(failAdvRec.Body.String(), "cli exited with status 2") || !strings.Contains(failAdvRec.Body.String(), "partial cli stdout") {
		t.Fatalf("expected 502 with cli exit status and output snippet, got code=%d body=%q", failAdvRec.Code, failAdvRec.Body.String())
	}

	if failAdvRec.Header().Get("X-Trading-AI-Engine") != "cli" ||
		failAdvRec.Header().Get("X-Trading-AI-Model") != "fail-model" {
		t.Fatalf("expected failed invocation identity, got %v", failAdvRec.Header())
	}

	failChatReq := httptest.NewRequest(http.MethodPost, "/internal/trading/ai/chat/stream", bytes.NewBufferString(`{"systemPrompt":"sys","messages":[{"role":"user","content":"hi"}]}`))
	failChatRec := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(failChatRec, failChatReq)
	if failChatRec.Code != http.StatusOK || !strings.Contains(failChatRec.Body.String(), "partial cli stdout") || !strings.Contains(failChatRec.Body.String(), "[CLI exited with code 2]") {
		t.Fatalf("expected streamed partial output and exit notice, got code=%d body=%q", failChatRec.Code, failChatRec.Body.String())
	}

	// 3. Successful CLI advise returns structured engineType, modelName, latencyMs
	if res := h.do("PUT", "/v1/trading/ai/config", map[string]any{
		"mode":      "cli",
		"cliHostId": "vps-cli",
		"cliTool":   "custom",
		"cliBinary": "okcli",
		"cliModel":  "ok-model",
	}, hdr); res.status != http.StatusOK {
		t.Fatalf("PUT okcli config failed: %d %s", res.status, string(res.body))
	}
	okAdvReq := httptest.NewRequest(http.MethodPost, "/internal/trading/ai/advise", bytes.NewBufferString(`{"systemPrompt":"sys","userPayload":"{}"}`))
	okAdvRec := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(okAdvRec, okAdvReq)
	if okAdvRec.Code != http.StatusOK {
		t.Fatalf("expected 200 for okcli advise, got %d %q", okAdvRec.Code, okAdvRec.Body.String())
	}
	var cliAdv internalAIAdviseResponse
	if err := json.Unmarshal(okAdvRec.Body.Bytes(), &cliAdv); err != nil {
		t.Fatalf("decode cli advise: %v", err)
	}
	if cliAdv.Mode != "cli" || cliAdv.EngineType != "cli" || cliAdv.ModelName != "ok-model" || cliAdv.LatencyMs < 0 {
		t.Fatalf("unexpected cli advise metadata: %+v", cliAdv)
	}

	// 4. Hermes advise prefers actual comp.Model over prof.DefaultModel
	hermesUp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if strings.HasSuffix(r.URL.Path, "/v1/chat/completions") {
			_, _ = w.Write([]byte(`{"id":"c2","model":"hermes-actual-v2","choices":[{"message":{"role":"assistant","content":"{\"analysis\":\"Hold\",\"actions\":[]}"}}]}`))
			return
		}
		_, _ = w.Write([]byte(`{"data":[{"id":"hermes-default"}]}`))
	}))
	defer hermesUp.Close()
	prof, err := h.wired.HermesSvc.Save(context.Background(), hermesx.Spec{
		Name:         "Override Desk",
		Slug:         "override-desk",
		BaseURL:      hermesUp.URL,
		APIKey:       "hermes-secret",
		AllowPrivate: true,
		DefaultModel: "hermes-default",
		Modules:      []string{hermesx.ModuleTrading},
	})
	if err != nil {
		t.Fatalf("save override profile: %v", err)
	}
	if res := h.do("PUT", "/v1/trading/ai/config", map[string]any{
		"mode":            "hermes",
		"hermesProfileId": prof.ID,
	}, hdr); res.status != http.StatusOK {
		t.Fatalf("PUT hermes override config failed: %d %s", res.status, string(res.body))
	}
	hAdvReq := httptest.NewRequest(http.MethodPost, "/internal/trading/ai/advise", bytes.NewBufferString(`{"systemPrompt":"sys","userPayload":"{}"}`))
	hAdvRec := httptest.NewRecorder()
	h.wired.TradingEgressProxy.ServeHTTP(hAdvRec, hAdvReq)
	if hAdvRec.Code != http.StatusOK {
		t.Fatalf("hermes override advise failed: %d %q", hAdvRec.Code, hAdvRec.Body.String())
	}
	var hAdv internalAIAdviseResponse
	if err := json.Unmarshal(hAdvRec.Body.Bytes(), &hAdv); err != nil {
		t.Fatalf("decode hermes advise: %v", err)
	}
	if hAdv.EngineType != "hermes" || hAdv.ModelName != "hermes-actual-v2" || hAdv.ProviderLabel != "Hermes: Override Desk (hermes-actual-v2)" {
		t.Fatalf("expected comp.Model preferred in hermes advise, got %+v", hAdv)
	}
}
