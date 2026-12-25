package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/aiquota"
)

func TestAIQuotasThroughTheGateway(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	now := time.Now().UTC()

	fake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/opencode":
			tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
			if tok == "oc-inactive" {
				w.WriteHeader(http.StatusForbidden)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"rolling": map[string]any{"usedPercent": 35, "resetsAt": now.Add(90 * time.Minute).Format(time.RFC3339)},
				"weekly":  map[string]any{"usedPercent": 52, "resetsAt": now.Add(4 * 24 * time.Hour).Format(time.RFC3339)},
				"monthly": map[string]any{"usedPercent": 18, "resetsAt": now.Add(18 * 24 * time.Hour).Format(time.RFC3339)},
			})
		case "/claude/token":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"access_token":  "secret-claude-at",
				"refresh_token": "secret-claude-rt",
				"expires_in":    3600,
			})
		case "/claude/usage":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"subscription_type": "pro",
				"five_hour":         map[string]any{"utilization": 60, "resets_at": now.Add(2 * time.Hour).Format(time.RFC3339)},
				"seven_day":         map[string]any{"utilization": 40, "resets_at": now.Add(5 * 24 * time.Hour).Format(time.RFC3339)},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	t.Cleanup(fake.Close)

	h.feat.AIQuota.Endpoints = aiquota.Endpoints{
		OpenCodeUsageURL:   fake.URL + "/opencode",
		ClaudeAuthorizeURL: "https://claude.ai/oauth/authorize",
		ClaudeTokenURL:     fake.URL + "/claude/token",
		ClaudeUsageURL:     fake.URL + "/claude/usage",
	}

	hdr := bearer(access)
	if r := h.do("GET", "/v1/ai-quotas/accounts", nil, nil); r.status != 401 {
		t.Fatalf("session required: %d", r.status)
	}
	if r := h.do("POST", "/v1/ai-quotas/accounts", map[string]any{"provider": "opencode", "label": "Go 1", "rawCredential": "oc-live-secret"}, hdr); r.status != 403 {
		t.Fatalf("create needs step-up: %d", r.status)
	}

	su := bearer(access)
	su["X-StepUp"] = h.stepUp(va, access)

	// 1. Create active OpenCode Go account — secret must never appear in response!
	add := h.do("POST", "/v1/ai-quotas/accounts", map[string]any{"provider": "opencode", "label": "Go Utama", "rawCredential": "oc-live-secret"}, su)
	if add.status != 200 || strings.Contains(string(add.body), "oc-live-secret") {
		t.Fatalf("create opencode: %d %s", add.status, add.body)
	}
	ocObj := add.json(t)
	ocID := ocObj["id"].(string)
	if ocObj["showOnDashboard"] != true {
		t.Fatalf("expected active opencode account on dashboard: %+v", ocObj)
	}

	// 2. Create inactive account — auto-hidden from dashboard!
	addFree := h.do("POST", "/v1/ai-quotas/accounts", map[string]any{"provider": "opencode", "label": "Go Non-Aktif", "rawCredential": "oc-inactive"}, su)
	if addFree.status != 200 || addFree.json(t)["showOnDashboard"] != false {
		t.Fatalf("expected inactive account hidden: %d %s", addFree.status, addFree.body)
	}

	// 3. OAuth PKCE start + exchange -> plaintext tokens must never leave the gateway!
	stRes := h.do("POST", "/v1/ai-quotas/oauth/start", map[string]any{"provider": "claude"}, su)
	if stRes.status != 200 {
		t.Fatalf("oauth start: %d %s", stRes.status, stRes.body)
	}
	state := stRes.json(t)["state"].(string)
	exRes := h.do("POST", "/v1/ai-quotas/oauth/exchange", map[string]any{"state": state, "input": "auth-code-1#" + state}, su)
	if exRes.status != 200 || strings.Contains(string(exRes.body), "secret-claude-") {
		t.Fatalf("oauth exchange leaked or failed: %d %s", exRes.status, exRes.body)
	}
	pendingID := exRes.json(t)["pendingId"].(string)
	clAdd := h.do("POST", "/v1/ai-quotas/accounts", map[string]any{"provider": "claude", "label": "Claude Pro", "pendingId": pendingID}, su)
	if clAdd.status != 200 || strings.Contains(string(clAdd.body), "secret-claude-") {
		t.Fatalf("save pending claude: %d %s", clAdd.status, clAdd.body)
	}

	// 4. Patch visibility to paused -> hidden from dashboard without step-up.
	patch := h.do("PATCH", "/v1/ai-quotas/accounts/"+ocID, map[string]any{"visibility": "paused"}, hdr)
	if patch.status != 200 || patch.json(t)["showOnDashboard"] != false {
		t.Fatalf("patch pause: %d %s", patch.status, patch.body)
	}

	// 5. History endpoint returns recorded sample.
	hist := h.do("GET", "/v1/ai-quotas/accounts/"+ocID+"/history?hours=24", nil, hdr)
	if hist.status != 200 || !strings.Contains(string(hist.body), `"primaryPct":35`) {
		t.Fatalf("history: %d %s", hist.status, hist.body)
	}

	// 6. Delete requires step-up.
	if r := h.do("DELETE", "/v1/ai-quotas/accounts/"+ocID, nil, hdr); r.status != 403 {
		t.Fatalf("delete needs step-up: %d", r.status)
	}
	if r := h.do("DELETE", "/v1/ai-quotas/accounts/"+ocID, nil, su); r.status != 204 {
		t.Fatalf("delete with step-up: %d", r.status)
	}
}
