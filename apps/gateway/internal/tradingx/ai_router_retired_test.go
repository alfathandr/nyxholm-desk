package tradingx

import "testing"

// A router stored with a role that no longer exists must keep working: falling back to the legacy
// single model would silently re-route every live AI call.
func TestRouterDropsRetiredRole(t *testing.T) {
	ctx, st := deskTestDB(t)
	db := st.DB
	old := `{"preset":"custom","roles":{
		"fast_scanner_and_guard":{"primaryModel":"gemini-4-neon","primaryEffort":"low","timeoutSeconds":33},
		"session_gameplan_and_flip":{"primaryModel":"gemini-4-neon","primaryEffort":"high","timeoutSeconds":90},
		"deep_audit_and_reeval":{"primaryModel":"gemini-4-neon","primaryEffort":"high","timeoutSeconds":180},
		"daily_research_journal":{"primaryModel":"gemini-4-neon","primaryEffort":"high","timeoutSeconds":240},
		"backtrade_replay_agent":{"primaryModel":"gemini-4-neon","primaryEffort":"low","timeoutSeconds":45},
		"whatsapp_message_composer":{"primaryModel":"gemini-4-neon","primaryEffort":"low","timeoutSeconds":4},
		"position_guardian":{"primaryModel":"gemini-4-neon","primaryEffort":"low","timeoutSeconds":12}}}`
	if _, err := db.ExecContext(ctx, `INSERT INTO trading_ai_router (id, config_json, revision, updated_at) VALUES (1, $1, 5, 1)`, old); err != nil {
		t.Fatal(err)
	}
	cfg, err := LoadRouterConfig(ctx, db)
	if err != nil || !cfg.Configured || cfg.Revision != 5 || len(cfg.Roles) != 6 || cfg.Roles[RoleFastScannerAndGuard].TimeoutSeconds != 33 {
		t.Fatalf("cfg=%+v err=%v", cfg, err)
	}
}
