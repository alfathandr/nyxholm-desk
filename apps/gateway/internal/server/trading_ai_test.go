package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
)

func TestTradingAIConfigAndHermesBridge(t *testing.T) {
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

	// 1. GET /v1/trading/ai/config lists Hermes profiles
	getRes := h.do("GET", "/v1/trading/ai/config", nil, hdr)
	if getRes.status != http.StatusOK {
		t.Fatalf("GET /v1/trading/ai/config status=%d body=%s", getRes.status, string(getRes.body))
	}
	if !strings.Contains(string(getRes.body), "Gold Desk") {
		t.Fatalf("expected profile in config response: %s", string(getRes.body))
	}

	// 2. PUT /v1/trading/ai/config selects Hermes profile
	putHermes := h.do("PUT", "/v1/trading/ai/config", map[string]any{
		"mode":            "hermes",
		"hermesProfileId": prof.ID,
	}, hdr)
	if putHermes.status != http.StatusOK {
		t.Fatalf("PUT hermes config status=%d body=%s", putHermes.status, string(putHermes.body))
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

	// 5. Any other mode is rejected
	bad := h.do("PUT", "/v1/trading/ai/config", map[string]any{"mode": "cli"}, hdr)
	if bad.status != http.StatusBadRequest {
		t.Fatalf("expected 400 for an unknown mode, got %d", bad.status)
	}
}
