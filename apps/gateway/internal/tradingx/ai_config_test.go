package tradingx

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/pgtest"
)

func TestLoadAndSaveAIConfigSQLite(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(ctx, pgtest.URL(t))
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = st.Close() }()

	def, err := LoadAIConfig(ctx, st.DB)
	if err != nil {
		t.Fatal(err)
	}
	if def.Mode != AIModeHermes {
		t.Fatalf("expected default mode hermes, got %q", def.Mode)
	}

	saved, err := SaveAIConfig(ctx, st.DB, AIConfig{
		Mode:            AIModeHermes,
		HermesProfileID: "profile-1",
		HermesModel:     "gemini-4-neon",
		HermesProvider:  "antigravity",
	})
	if err != nil {
		t.Fatal(err)
	}
	if saved.UpdatedAt == 0 {
		t.Fatal("expected updatedAt to be populated")
	}

	reloaded, err := LoadAIConfig(ctx, st.DB)
	if err != nil {
		t.Fatal(err)
	}
	if reloaded.Mode != AIModeHermes || reloaded.HermesProfileID != "profile-1" || reloaded.HermesModel != "gemini-4-neon" || reloaded.HermesProvider != "antigravity" {
		t.Fatalf("unexpected reloaded config: %+v", reloaded)
	}
}

func TestConnectProxyInternalAIHandlerPeerGated(t *testing.T) {
	p := NewConnectProxy(nil)
	p.SetAllowedPeerHost("trading-engine.internal")
	p.SetInternalHandler(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))

	// Unauthorized remote IP must be rejected with 403
	req := httptest.NewRequest(http.MethodPost, "/internal/trading/ai/advise", strings.NewReader(`{}`))
	req.RemoteAddr = "10.99.0.5:54321"
	rec := httptest.NewRecorder()
	p.ServeHTTP(rec, req)
	if rec.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for unauthorized peer, got %d", rec.Code)
	}

	// Non-internal POST path still rejected with 405
	req2 := httptest.NewRequest(http.MethodPost, "/other/path", nil)
	rec2 := httptest.NewRecorder()
	p.ServeHTTP(rec2, req2)
	if rec2.Code != http.StatusMethodNotAllowed {
		t.Fatalf("expected 405 for non-internal path, got %d", rec2.Code)
	}
}

func TestValidateAIConfigHermesProvider(t *testing.T) {
	cfg, err := ValidateAIConfig(AIConfig{Mode: AIModeHermes, HermesModel: "gemini-4-neon", HermesProvider: " openrouter "})
	if err != nil || cfg.HermesProvider != "openrouter" {
		t.Fatalf("provider kept: %v %q", err, cfg.HermesProvider)
	}
	cfg, _ = ValidateAIConfig(AIConfig{Mode: AIModeHermes, HermesProvider: "openrouter"})
	if cfg.HermesProvider != "" {
		t.Fatalf("provider must reset with empty model, got %q", cfg.HermesProvider)
	}
	if _, err := ValidateAIConfig(AIConfig{Mode: "cli"}); err == nil {
		t.Fatal("only the hermes mode exists")
	}
	if _, err := ValidateAIConfig(AIConfig{Mode: AIModeHermes, HermesModel: "m", HermesProvider: "bad provider!"}); err == nil {
		t.Fatal("expected invalid provider error")
	}
}
