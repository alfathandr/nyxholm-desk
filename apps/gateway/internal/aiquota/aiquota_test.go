package aiquota

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/events"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

func newTestService(t *testing.T, ep Endpoints) (*Service, *events.Hub, func()) {
	t.Helper()
	ctx := context.Background()
	st, err := store.Open(ctx, ":memory:")
	if err != nil {
		t.Fatalf("open store: %v", err)
	}
	kek := make([]byte, 32)
	_, _ = rand.Read(kek)
	env, err := crypto.NewEnvelope(kek)
	if err != nil {
		t.Fatalf("envelope: %v", err)
	}
	hub := events.New()
	svc := New(st.DB, env, &http.Client{Timeout: 5 * time.Second}, hub, nil)
	svc.Endpoints = ep
	return svc, hub, func() { _ = st.Close() }
}

func makeFakeJWT(claims map[string]any) string {
	h := base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"none"}`))
	b, _ := json.Marshal(claims)
	p := base64.RawURLEncoding.EncodeToString(b)
	return h + "." + p + ".sig"
}

func TestAllFourProvidersAndMultiAccountAutoHide(t *testing.T) {
	ctx := context.Background()
	now := time.Date(2026, 11, 26, 12, 0, 0, 0, time.UTC)

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/claude/usage":
			if r.Header.Get("anthropic-beta") != "oauth-2025-04-20" {
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
			if tok == "claude-free" {
				w.WriteHeader(http.StatusForbidden)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"subscription_type": "max",
				"five_hour":         map[string]any{"utilization": 42.5, "resets_at": now.Add(2 * time.Hour).Format(time.RFC3339)},
				"seven_day":         map[string]any{"utilization": 28.0, "resets_at": now.Add(4 * 24 * time.Hour).Format(time.RFC3339)},
				"seven_day_opus":    map[string]any{"utilization": 15.0, "resets_at": now.Add(4 * 24 * time.Hour).Format(time.RFC3339)},
				"extra_usage":       map[string]any{"is_enabled": true, "used_credits": 1250, "monthly_limit": 5000},
			})
		case "/codex/usage":
			tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
			if tok == "codex-free" {
				_ = json.NewEncoder(w).Encode(map[string]any{"plan_type": "free"})
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"plan_type": "pro",
				"rate_limit": map[string]any{
					"allowed":       true,
					"limit_reached": false,
					"primary_window": map[string]any{
						"used_percent":         18,
						"limit_window_seconds": 18000,
						"reset_at":             now.Add(3 * time.Hour).Unix(),
					},
					"secondary_window": map[string]any{
						"used_percent":         64,
						"limit_window_seconds": 604800,
						"reset_at":             now.Add(5 * 24 * time.Hour).Unix(),
					},
				},
				"additional_rate_limits": []any{
					map[string]any{
						"limit_name": "gpt-reserve",
						"rate_limit": map[string]any{
							"primary_window": map[string]any{"used_percent": 0, "limit_window_seconds": 604800, "reset_at": now.Add(7 * 24 * time.Hour).Unix()},
						},
					},
				},
				"credits": map[string]any{"has_credits": true, "balance": "12.50"},
			})
		case "/antigravity/daily":
			tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
			if tok == "ag-free" {
				w.WriteHeader(http.StatusForbidden)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"response": map[string]any{
					"paidTier": map[string]any{"name": "Google AI Ultra"},
					"groups": []any{
						map[string]any{
							"displayName": "Gemini Models",
							"buckets": []any{
								map[string]any{"bucketId": "gemini-5h", "displayName": "5-hour", "remainingFraction": 0.75, "resetTime": now.Add(2 * time.Hour).Format(time.RFC3339)},
								map[string]any{"bucketId": "gemini-weekly", "displayName": "Weekly", "remainingFraction": 1.0, "resetTime": now.Add(7 * 24 * time.Hour).Format(time.RFC3339)},
							},
						},
						map[string]any{
							"displayName": "Claude & GPT",
							"buckets": []any{
								map[string]any{"bucketId": "3p-5h", "displayName": "5-hour", "remainingFraction": 0.40, "resetTime": now.Add(1 * time.Hour).Format(time.RFC3339)},
							},
						},
					},
				},
			})
		case "/opencode/usage":
			tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
			if tok == "oc-inactive" {
				w.WriteHeader(http.StatusForbidden)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"rolling": map[string]any{"usedPercent": 0, "resetsAt": now.Add(5 * time.Hour).Format(time.RFC3339)},
				"weekly":  map[string]any{"usedPercent": 33, "resetsAt": now.Add(3 * 24 * time.Hour).Format(time.RFC3339)},
				"monthly": map[string]any{"usedPercent": 12, "resetsAt": now.Add(20 * 24 * time.Hour).Format(time.RFC3339)},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	ep := Endpoints{
		ClaudeUsageURL:      srv.URL + "/claude/usage",
		CodexUsageURL:       srv.URL + "/codex/usage",
		AntigravityDailyURL: srv.URL + "/antigravity/daily",
		OpenCodeUsageURL:    srv.URL + "/opencode/usage",
	}
	svc, _, closeFn := newTestService(t, ep)
	defer closeFn()
	svc.Now = func() time.Time { return now }

	// 1. Two Claude accounts: one Max (subscribed), one Free (auto-hidden!)
	c1, err := svc.Save(ctx, Spec{Provider: ProviderClaude, Label: "Claude Utama", RawCredential: "claude-max"})
	if err != nil {
		t.Fatalf("save claude 1: %v", err)
	}
	if !c1.ShowOnDashboard || c1.SubscriptionStatus != SubSubscribed || c1.PlanName != "Max" {
		t.Fatalf("unexpected claude 1: %+v", c1)
	}
	if c1.Snapshot == nil || len(c1.Snapshot.Windows) != 3 || len(c1.Snapshot.Extras) != 1 {
		t.Fatalf("expected 3 windows (5h, 7d, opus) + extra_usage, got %+v", c1.Snapshot)
	}

	c2, err := svc.Save(ctx, Spec{Provider: ProviderClaude, Label: "Claude Gratis", RawCredential: "claude-free"})
	if err != nil {
		t.Fatalf("save claude 2: %v", err)
	}
	if c2.ShowOnDashboard || c2.SubscriptionStatus != SubUnsubscribed {
		t.Fatalf("expected free claude account auto-hidden, got %+v", c2)
	}

	// 2. Two Codex accounts: Pro (shown) and Free (auto-hidden)
	x1, err := svc.Save(ctx, Spec{Provider: ProviderCodex, Label: "Codex Pro", RawCredential: makeFakeJWT(map[string]any{"https://api.openai.com/auth": map[string]any{"chatgpt_account_id": "acct_123"}})})
	if err != nil {
		t.Fatalf("save codex 1: %v", err)
	}
	if !x1.ShowOnDashboard || x1.PlanName != "ChatGPT Pro" || len(x1.Snapshot.Windows) != 3 {
		t.Fatalf("unexpected codex pro: %+v", x1)
	}
	if !x1.Snapshot.Windows[2].Untouched || x1.Snapshot.Windows[2].ResetsAt != 0 {
		t.Fatalf("expected untouched reserve pool to clear placeholder reset, got %+v", x1.Snapshot.Windows[2])
	}

	x2, err := svc.Save(ctx, Spec{Provider: ProviderCodex, Label: "Codex Free", RawCredential: "codex-free"})
	if err != nil {
		t.Fatalf("save codex free: %v", err)
	}
	if x2.ShowOnDashboard || x2.SubscriptionStatus != SubUnsubscribed {
		t.Fatalf("expected free codex auto-hidden, got %+v", x2)
	}

	// 3. Antigravity: Ultra (with untouched weekly bucket stripped) + Free (403 auto-hidden)
	ag1, err := svc.Save(ctx, Spec{Provider: ProviderAntigravity, Label: "AG Utama", RawCredential: "ag-ultra"})
	if err != nil {
		t.Fatalf("save antigravity: %v", err)
	}
	if !ag1.ShowOnDashboard || ag1.PlanName != "Google AI Ultra" || len(ag1.Snapshot.Windows) != 3 {
		t.Fatalf("unexpected antigravity: %+v", ag1)
	}
	if !ag1.Snapshot.Windows[1].Untouched || ag1.Snapshot.Windows[1].ResetsAt != 0 {
		t.Fatalf("expected untouched Gemini weekly bucket to clear rolling reset, got %+v", ag1.Snapshot.Windows[1])
	}
	ag2, err := svc.Save(ctx, Spec{Provider: ProviderAntigravity, Label: "AG Free", RawCredential: "ag-free"})
	if err != nil {
		t.Fatalf("save ag free: %v", err)
	}
	if ag2.ShowOnDashboard {
		t.Fatalf("expected free antigravity hidden")
	}

	// 4. OpenCode Go: Active + Inactive
	oc1, err := svc.Save(ctx, Spec{Provider: ProviderOpenCode, Label: "OpenCode Utama", RawCredential: "oc_sk_live_123"})
	if err != nil {
		t.Fatalf("save opencode: %v", err)
	}
	if !oc1.ShowOnDashboard || oc1.AuthMode != AuthAPIKey || len(oc1.Snapshot.Windows) != 3 {
		t.Fatalf("unexpected opencode: %+v", oc1)
	}
	if !oc1.Snapshot.Windows[0].Untouched || oc1.Snapshot.Windows[0].ResetsAt != 0 {
		t.Fatalf("expected 0%% OpenCode rolling window to clear placeholder reset, got %+v", oc1.Snapshot.Windows[0])
	}

	// Pause an active account -> immediately hidden from dashboard!
	paused := VisibilityPaused
	c1Paused, err := svc.Patch(ctx, c1.ID, PatchSpec{Visibility: &paused})
	if err != nil {
		t.Fatalf("patch pause: %v", err)
	}
	if c1Paused.ShowOnDashboard {
		t.Fatalf("expected paused account hidden from dashboard")
	}

	// History was recorded for active accounts.
	hist, err := svc.History(ctx, x1.ID, 24)
	if err != nil || len(hist) != 1 || hist[0].PrimaryPct != 18 || hist[0].WeeklyPct != 64 {
		t.Fatalf("unexpected history: %+v err=%v", hist, err)
	}
}

func TestOAuthPKCEExchangeRefreshAndBackoff(t *testing.T) {
	ctx := context.Background()
	now := time.Date(2026, 11, 26, 12, 0, 0, 0, time.UTC)
	var usageCalls atomic.Int32
	var refreshCalls atomic.Int32

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/oauth/token":
			var body map[string]string
			_ = json.NewDecoder(r.Body).Decode(&body)
			if body["grant_type"] == "authorization_code" {
				_ = json.NewEncoder(w).Encode(map[string]any{
					"access_token":  "tok-v1",
					"refresh_token": "ref-v1",
					"expires_in":    3600,
				})
				return
			}
			if body["grant_type"] == "refresh_token" && body["refresh_token"] == "ref-v1" {
				refreshCalls.Add(1)
				_ = json.NewEncoder(w).Encode(map[string]any{
					"access_token":  "tok-v2",
					"refresh_token": "ref-v2",
					"expires_in":    3600,
				})
				return
			}
			w.WriteHeader(http.StatusUnauthorized)
		case "/claude/usage":
			n := usageCalls.Add(1)
			tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
			if n == 2 && tok == "tok-v1" {
				// Simulate expired token -> should trigger automatic refresh to tok-v2!
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			if n == 4 {
				// Simulate 429 rate limit with Retry-After -> should set backoff & preserve subscribed status!
				w.Header().Set("Retry-After", "120")
				w.WriteHeader(http.StatusTooManyRequests)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"five_hour": map[string]any{"utilization": 25, "resets_at": now.Add(4 * time.Hour).Format(time.RFC3339)},
				"seven_day": map[string]any{"utilization": 10, "resets_at": now.Add(6 * 24 * time.Hour).Format(time.RFC3339)},
			})
		}
	}))
	defer srv.Close()

	svc, hub, closeFn := newTestService(t, Endpoints{
		ClaudeAuthorizeURL: "https://claude.ai/oauth/authorize",
		ClaudeTokenURL:     srv.URL + "/oauth/token",
		ClaudeUsageURL:     srv.URL + "/claude/usage",
	})
	defer closeFn()
	svc.Now = func() time.Time { return now }

	eventsCh, unsub := hub.Subscribe()
	defer unsub()

	start, err := svc.StartOAuth(ProviderClaude, "")
	if err != nil || !strings.Contains(start.AuthorizeURL, "code_challenge=") {
		t.Fatalf("start oauth failed: %+v err=%v", start, err)
	}
	ex, err := svc.ExchangeOAuth(ctx, start.State, "my-auth-code#"+start.State)
	if err != nil || ex.PendingID == "" || !ex.HasRefresh || ex.Preview == nil {
		t.Fatalf("exchange failed: %+v err=%v", ex, err)
	}

	acct, err := svc.Save(ctx, Spec{Provider: ProviderClaude, Label: "Claude PKCE", PendingID: ex.PendingID})
	if err != nil || !acct.HasRefreshToken || acct.AuthMode != AuthOAuth {
		t.Fatalf("save from pendingId failed: %+v err=%v", acct, err)
	}

	// Next refresh returns 401 for tok-v1 -> auto refreshes to tok-v2 and succeeds!
	acct, err = svc.RefreshAccount(ctx, acct.ID, true, nil)
	if err != nil || refreshCalls.Load() != 1 || acct.SubscriptionStatus != SubSubscribed {
		t.Fatalf("expected auto refresh on 401, got acct=%+v refreshes=%d err=%v", acct, refreshCalls.Load(), err)
	}

	// Next refresh returns 429 -> sets backoff and preserves subscribed status!
	acct, err = svc.RefreshAccount(ctx, acct.ID, true, nil)
	if err != nil || acct.BackoffUntil != now.Unix()+120 || !acct.ShowOnDashboard {
		t.Fatalf("expected 429 backoff preserving subscribed state, got %+v err=%v", acct, err)
	}

	// Verify SSE event was published.
	select {
	case ev := <-eventsCh:
		if ev.Type != "aiquota" {
			t.Fatalf("expected aiquota SSE event, got %s", ev.Type)
		}
	default:
		t.Fatalf("expected SSE event on hub")
	}
}

func TestParseCredentialPaste(t *testing.T) {
	c, err := ParseCredentialPaste(ProviderClaude, `{"claudeAiOauth":{"accessToken":"at1","refreshToken":"rt1","expiresAt":1800000000000}}`)
	if err != nil || c.AccessToken != "at1" || c.RefreshToken != "rt1" || c.ExpiresAt != 1800000000 {
		t.Fatalf("claude paste failed: %+v err=%v", c, err)
	}
	x, err := ParseCredentialPaste(ProviderCodex, `{"tokens":{"access_token":"at2","refresh_token":"rt2","account_id":"acct_9"}}`)
	if err != nil || x.AccessToken != "at2" || x.RefreshToken != "rt2" || x.AccountID != "acct_9" {
		t.Fatalf("codex paste failed: %+v err=%v", x, err)
	}
	o, err := ParseCredentialPaste(ProviderOpenCode, "oc_sk_test_key")
	if err != nil || o.APIKey != "oc_sk_test_key" {
		t.Fatalf("opencode paste failed: %+v err=%v", o, err)
	}
	agRaw, err := ParseCredentialPaste(ProviderAntigravity, "1//0g_test_refresh_token")
	if err != nil || agRaw.RefreshToken != "1//0g_test_refresh_token" || agRaw.AccessToken != "" {
		t.Fatalf("antigravity raw refresh paste failed: %+v err=%v", agRaw, err)
	}
	agFile, err := ParseCredentialPaste(ProviderAntigravity, `{"accounts":[{"refreshToken":"1//abc","managedProjectId":"proj-1","clientSecret":"sec-1"}]}`)
	if err != nil || agFile.RefreshToken != "1//abc" || agFile.AccountID != "proj-1" || agFile.ClientSecret != "sec-1" {
		t.Fatalf("antigravity accounts json paste failed: %+v err=%v", agFile, err)
	}
}

func TestAntigravityOAuthClientSecretFlow(t *testing.T) {
	ctx := context.Background()
	now := time.Date(2026, 11, 26, 12, 0, 0, 0, time.UTC)
	var quotaCalls atomic.Int32
	var refreshCalls atomic.Int32

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/google/token":
			if err := r.ParseForm(); err != nil {
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			grantType := r.FormValue("grant_type")
			secret := r.FormValue("client_secret")
			if secret == "" {
				w.WriteHeader(http.StatusBadRequest)
				_ = json.NewEncoder(w).Encode(map[string]any{
					"error":             "invalid_request",
					"error_description": "client_secret is missing.",
				})
				return
			}
			if secret != "test-ag-secret" {
				w.WriteHeader(http.StatusUnauthorized)
				_ = json.NewEncoder(w).Encode(map[string]any{
					"error":             "invalid_client",
					"error_description": "Unauthorized",
				})
				return
			}
			switch grantType {
			case "authorization_code":
				_ = json.NewEncoder(w).Encode(map[string]any{
					"access_token":  "ag-tok-v1",
					"refresh_token": "1//ag-ref-v1",
					"id_token":      makeFakeJWT(map[string]any{"email": "trader@example.com"}),
					"expires_in":    3600,
				})
			case "refresh_token":
				refreshCalls.Add(1)
				_ = json.NewEncoder(w).Encode(map[string]any{
					"access_token": "ag-tok-v2",
					"expires_in":   3600,
				})
			default:
				w.WriteHeader(http.StatusBadRequest)
			}
		case "/antigravity/daily":
			if !strings.Contains(r.Header.Get("User-Agent"), "2.34.0") {
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			n := quotaCalls.Add(1)
			tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
			if n == 2 && tok == "ag-tok-v1" {
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"response": map[string]any{
					"paidTier": map[string]any{"name": "Google AI Pro"},
					"groups": []any{
						map[string]any{
							"displayName": "Gemini Models",
							"buckets": []any{
								map[string]any{"bucketId": "gemini-5h", "displayName": "5-hour", "remainingFraction": 0.80, "resetTime": now.Add(2 * time.Hour).Format(time.RFC3339)},
							},
						},
					},
				},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	svc, _, closeFn := newTestService(t, Endpoints{
		GoogleAuthorizeURL:  "https://accounts.google.com/o/oauth2/v2/auth",
		GoogleTokenURL:      srv.URL + "/google/token",
		AntigravityDailyURL: srv.URL + "/antigravity/daily",
	})
	defer closeFn()
	svc.Now = func() time.Time { return now }

	// 1. Without configured server secret, StartOAuthWithSecret flags NeedsClientSecret=true.
	start, err := svc.StartOAuthWithSecret(ProviderAntigravity, "", "")
	if err != nil || !start.NeedsClientSecret {
		t.Fatalf("expected NeedsClientSecret=true, got %+v err=%v", start, err)
	}

	callbackURL := "http://localhost:51121/oauth-callback?state=" + start.State + "&code=4/0AfrIepTestCode"

	// 2. Exchanging without client_secret returns clear missing_client_secret AuthError AND preserves session.
	_, err = svc.ExchangeOAuthWithSecret(ctx, start.State, callbackURL, "")
	var authErr *AuthError
	if !errors.As(err, &authErr) || authErr.Code != "missing_client_secret" {
		t.Fatalf("expected missing_client_secret AuthError, got %v", err)
	}

	// 3. Retrying with client_secret succeeds using the preserved session.
	ex, err := svc.ExchangeOAuthWithSecret(ctx, start.State, callbackURL, "test-ag-secret")
	if err != nil || ex.PendingID == "" || !ex.HasRefresh || ex.AccountHint != "trader@example.com" || ex.Preview == nil {
		t.Fatalf("retry exchange with client_secret failed: %+v err=%v", ex, err)
	}

	// 4. Saving persists sealed ClientSecret; subsequent 401 refresh sends client_secret and succeeds.
	acct, err := svc.Save(ctx, Spec{Provider: ProviderAntigravity, Label: "Antigravity Pro", PendingID: ex.PendingID})
	if err != nil || !acct.HasRefreshToken || acct.PlanName != "Google AI Pro" {
		t.Fatalf("save antigravity account failed: %+v err=%v", acct, err)
	}
	acct, err = svc.RefreshAccount(ctx, acct.ID, true, nil)
	if err != nil || refreshCalls.Load() != 1 || acct.SubscriptionStatus != SubSubscribed {
		t.Fatalf("expected auto refresh with stored client_secret, got acct=%+v refreshes=%d err=%v", acct, refreshCalls.Load(), err)
	}

	// 5. Raw refresh token paste via TestRaw automatically refreshes using ClientSecret.
	res, err := svc.TestRaw(ctx, Spec{
		Provider:      ProviderAntigravity,
		RawCredential: "1//ag-ref-v1",
		Credentials:   &Credentials{ClientSecret: "test-ag-secret"},
	})
	if err != nil || !res.OK || res.Plan != "Google AI Pro" || refreshCalls.Load() != 2 {
		t.Fatalf("TestRaw with refresh token failed: res=%+v refreshes=%d err=%v", res, refreshCalls.Load(), err)
	}

	// 6. With server-level AntigravityClientSecret configured, NeedsClientSecret is false.
	svc.AntigravityClientSecret = "test-ag-secret"
	startWithEnv, err := svc.StartOAuthWithSecret(ProviderAntigravity, "", "")
	if err != nil || startWithEnv.NeedsClientSecret {
		t.Fatalf("expected NeedsClientSecret=false when server secret set, got %+v err=%v", startWithEnv, err)
	}
}
