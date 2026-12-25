package server

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestHermesProfileModuleAccessAndScopedActions(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)
	grant := h.do("POST", "/v1/auth/stepup/begin?allowTrusted=true", nil, hdr)
	if grant.status != http.StatusCreated {
		t.Fatalf("stepup: %d", grant.status)
	}
	hdr["X-StepUp"] = grant.json(t)["token"].(string)

	// 1. Create a profile with grouped modules checked (infra + business).
	created := h.do("POST", "/v1/hermes/profiles", map[string]any{
		"name":         "DevOps",
		"slug":         "devops",
		"baseUrl":      "http://127.0.0.1:8642",
		"apiKey":       "secret-key",
		"allowPrivate": true,
		"modules":      []string{"business", "infra", "infra"},
	}, hdr)
	if created.status != http.StatusOK {
		t.Fatalf("create profile: %d %s", created.status, created.body)
	}
	prof := created.json(t)
	id := prof["id"].(string)
	mods := prof["modules"].([]any)
	if len(mods) != 2 || mods[0] != "infra" || mods[1] != "business" {
		t.Fatalf("expected canonical deduped [infra business], got %v", mods)
	}

	// 2. Full API access inside `infra`: create, list, and delete an uptime monitor via universal `api`.
	addMon := h.do("POST", "/v1/hermes/profiles/"+id+"/module-actions", map[string]any{
		"module": "infra",
		"action": "api",
		"params": map[string]any{
			"method": "POST",
			"path":   "/v1/uptime/monitors",
			"body": map[string]any{
				"name":        "API Health",
				"url":         "https://example.com/health",
				"intervalSec": 60,
			},
		},
	}, hdr)
	if addMon.status != http.StatusOK || !strings.Contains(string(addMon.body), `"ok":true`) {
		t.Fatalf("full infra api POST /v1/uptime/monitors failed: %d %s", addMon.status, addMon.body)
	}
	addMonData := addMon.json(t)["data"].(map[string]any)
	monID := addMonData["id"].(string)
	if monID == "" {
		t.Fatalf("expected monitor id in full api response: %s", addMon.body)
	}

	listMon := h.do("POST", "/v1/hermes/profiles/"+id+"/module-actions", map[string]any{
		"module": "infra",
		"action": "api",
		"params": map[string]any{
			"method": "GET",
			"path":   "/v1/uptime/monitors",
		},
	}, hdr)
	if listMon.status != http.StatusOK || !strings.Contains(string(listMon.body), "API Health") {
		t.Fatalf("full infra api GET /v1/uptime/monitors failed: %d %s", listMon.status, listMon.body)
	}

	delMon := h.do("POST", "/v1/hermes/profiles/"+id+"/module-actions", map[string]any{
		"module": "infra",
		"action": "api",
		"params": map[string]any{
			"method": "DELETE",
			"path":   "/v1/uptime/monitors/" + monID,
		},
	}, hdr)
	if delMon.status != http.StatusOK || !strings.Contains(string(delMon.body), `"ok":true`) {
		t.Fatalf("full infra api DELETE /v1/uptime/monitors failed: %d %s", delMon.status, delMon.body)
	}

	// 3. Full API access inside `business`: list notifications & revenue summary.
	okBiz := h.do("POST", "/v1/hermes/profiles/"+id+"/module-actions", map[string]any{
		"module": "business",
		"action": "api",
		"params": map[string]any{
			"method": "GET",
			"path":   "/v1/notifications",
		},
	}, hdr)
	if okBiz.status != http.StatusOK || !strings.Contains(string(okBiz.body), `"ok":true`) {
		t.Fatalf("full business api GET /v1/notifications failed: %d %s", okBiz.status, okBiz.body)
	}

	// 4. Hard security boundaries: Vault, Auth, Hermes, SSH recordings, and path traversal are ALWAYS 403 Forbidden.
	for _, blocked := range []struct {
		mod  string
		path string
	}{
		{"infra", "/v1/vault/bundle"},
		{"infra", "/v1/monitor/../vault/bundle"},
		{"infra", "/v1/auth/sessions"},
		{"infra", "/v1/hermes/profiles"},
		{"infra", "/v1/ssh/recordings/rec-1"},
		{"infra", "/v1/notifications"}, // cross-module path mismatch
	} {
		resp := h.do("POST", "/v1/hermes/profiles/"+id+"/module-actions", map[string]any{
			"module": blocked.mod,
			"action": "api",
			"params": map[string]any{"method": "GET", "path": blocked.path},
		}, hdr)
		if resp.status != http.StatusForbidden {
			t.Fatalf("expected 403 for blocked path %s under %s, got %d %s", blocked.path, blocked.mod, resp.status, resp.body)
		}
	}

	// 5. Unauthorized module (`mail` unchecked) is strictly rejected with 403 Forbidden.
	denied := h.do("POST", "/v1/hermes/profiles/"+id+"/module-actions", map[string]any{
		"module": "mail",
		"action": "mail_list_inbox",
	}, hdr)
	if denied.status != http.StatusForbidden {
		t.Fatalf("expected 403 for unchecked module, got %d %s", denied.status, denied.body)
	}

	// 6. Reject unknown module IDs on PATCH /modules.
	badMod := h.do("PATCH", "/v1/hermes/profiles/"+id+"/modules", map[string]any{
		"modules": []string{"vault"},
	}, hdr)
	if badMod.status != http.StatusBadRequest {
		t.Fatalf("expected 400 for disallowed/unknown module vault, got %d %s", badMod.status, badMod.body)
	}

	// 7. Revoke `infra` via PATCH /modules and verify `infra` action is now 403.
	updated := h.do("PATCH", "/v1/hermes/profiles/"+id+"/modules", map[string]any{
		"modules": []string{"platforms"},
	}, hdr)
	if updated.status != http.StatusOK {
		t.Fatalf("patch modules: %d %s", updated.status, updated.body)
	}
	revoked := h.do("POST", "/v1/hermes/profiles/"+id+"/module-actions", map[string]any{
		"module": "infra",
		"action": "list_status",
	}, hdr)
	if revoked.status != http.StatusForbidden {
		t.Fatalf("expected 403 after revoking infra, got %d %s", revoked.status, revoked.body)
	}
}

func TestHermesConnectedProfileReceivesLiveModuleContextOnEveryTurn(t *testing.T) {
	var (
		mu       sync.Mutex
		captured []map[string]any
	)
	fakeHermes := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/p/ops/v1/chat/completions":
			var body map[string]any
			_ = json.NewDecoder(r.Body).Decode(&body)
			mu.Lock()
			captured = append(captured, body)
			mu.Unlock()
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("X-Hermes-Session-Id", "remote-sess-ops-1")
			_, _ = w.Write([]byte(`{"id":"cmpl-1","model":"ops","choices":[{"message":{"role":"assistant","content":"Siap, saya mengelola modul tersebut."}}]}`))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer fakeHermes.Close()

	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)
	grant := h.do("POST", "/v1/auth/stepup/begin?allowTrusted=true", nil, hdr)
	if grant.status != http.StatusCreated {
		t.Fatalf("stepup: %d", grant.status)
	}
	hdr["X-StepUp"] = grant.json(t)["token"].(string)

	// Create connected Ops profile with infra + business modules checked.
	created := h.do("POST", "/v1/hermes/profiles", map[string]any{
		"name":         "Ops Admin",
		"slug":         "ops",
		"baseUrl":      fakeHermes.URL,
		"apiKey":       "ops-secret",
		"allowPrivate": true,
		"modules":      []string{"infra", "business"},
	}, hdr)
	if created.status != http.StatusOK {
		t.Fatalf("create profile: %d %s", created.status, created.body)
	}
	profileID := created.json(t)["id"].(string)

	// Turn 1: send chat completion and verify BOTH system prompt and latest user message contain live module context.
	turn1 := h.do("POST", "/v1/hermes/profiles/"+profileID+"/chat", map[string]any{
		"sessionId": "sess-ops-1",
		"messages":  []map[string]string{{"role": "user", "content": "Modul apa saja yang kamu kelola?"}},
	}, hdr)
	if turn1.status != http.StatusOK {
		t.Fatalf("turn1 chat complete: %d %s", turn1.status, turn1.body)
	}

	// Execute an authorized infra action, then verify Turn 2 receives the recent action summary.
	act := h.do("POST", "/v1/hermes/profiles/"+profileID+"/module-actions", map[string]any{
		"module": "infra",
		"action": "list_status",
	}, hdr)
	if act.status != http.StatusOK {
		t.Fatalf("infra action: %d %s", act.status, act.body)
	}

	turn2 := h.do("POST", "/v1/hermes/profiles/"+profileID+"/chat", map[string]any{
		"sessionId": "remote-sess-ops-1",
		"messages": []map[string]string{
			{"role": "user", "content": "Modul apa saja yang kamu kelola?"},
			{"role": "assistant", "content": "Server & Monitoring dan Revenue & Notifikasi."},
			{"role": "user", "content": "Bagaimana hasil pengecekan tadi?"},
		},
	}, hdr)
	if turn2.status != http.StatusOK {
		t.Fatalf("turn2 chat complete: %d %s", turn2.status, turn2.body)
	}

	// Now change modules mid-session: revoke infra+business, grant whatsapp only.
	if res := h.do("PATCH", "/v1/hermes/profiles/"+profileID+"/modules", map[string]any{
		"modules": []string{"whatsapp"},
	}, hdr); res.status != http.StatusOK {
		t.Fatalf("patch modules: %d %s", res.status, res.body)
	}

	// Turn 3 (multimodal user message on the SAME resumed session): verify whatsapp is now authorized and infra is denied, while image_url is preserved!
	turn3 := h.do("POST", "/v1/hermes/profiles/"+profileID+"/chat", map[string]any{
		"sessionId": "remote-sess-ops-1",
		"messages": []map[string]any{
			{
				"role": "user",
				"content": []map[string]any{
					{"type": "text", "text": "Sekarang modul apa yang aktif?"},
					{"type": "image_url", "image_url": map[string]string{"url": "data:image/png;base64,iVBORw0K"}},
				},
			},
		},
	}, hdr)
	if turn3.status != http.StatusOK {
		t.Fatalf("turn3 chat complete: %d %s", turn3.status, turn3.body)
	}

	mu.Lock()
	defer mu.Unlock()
	if len(captured) != 3 {
		t.Fatalf("expected 3 upstream requests, got %d", len(captured))
	}

	t1Msgs := captured[0]["messages"].([]any)
	t1Sys := t1Msgs[0].(map[string]any)["content"].(string)
	t1User := t1Msgs[len(t1Msgs)-1].(map[string]any)["content"].(string)
	for _, want := range []string{"Ops Admin", "FULL ACCESS", "Server & Monitoring", "Revenue & Notifikasi", "/v1/monitor/hosts", "/v1/notifications", "#### [infra]", "#### [business]"} {
		if !strings.Contains(t1Sys, want) {
			t.Fatalf("turn1 system prompt missing %q", want)
		}
		if !strings.Contains(t1User, want) {
			t.Fatalf("turn1 user context envelope missing %q", want)
		}
	}
	if strings.Contains(t1User, "wa_send_message") || strings.Contains(t1User, "gmail_api") {
		t.Fatalf("turn1 leaked unauthorized action commands in user envelope: %s", t1User)
	}

	t2Msgs := captured[1]["messages"].([]any)
	t2FirstUser := t2Msgs[1].(map[string]any)["content"].(string)
	t2LastUser := t2Msgs[len(t2Msgs)-1].(map[string]any)["content"].(string)
	if strings.Contains(t2FirstUser, "<nyxholm-context>") {
		t.Fatalf("earlier user message should not be polluted with <nyxholm-context>")
	}
	if !strings.Contains(t2LastUser, "Infrastructure status refreshed.") {
		t.Fatalf("turn2 user context envelope missing recent action summary: %s", t2LastUser)
	}

	t3Msgs := captured[2]["messages"].([]any)
	t3Parts := t3Msgs[len(t3Msgs)-1].(map[string]any)["content"].([]any)
	if len(t3Parts) != 3 {
		t.Fatalf("expected 3 multimodal parts (context + text + image_url), got %d: %+v", len(t3Parts), t3Parts)
	}
	t3Ctx := t3Parts[0].(map[string]any)["text"].(string)
	if !strings.Contains(t3Ctx, "wa_api") || !strings.Contains(t3Ctx, "#### [whatsapp]") {
		t.Fatalf("turn3 context missing newly granted whatsapp module: %s", t3Ctx)
	}
	if strings.Contains(t3Ctx, "/v1/monitor/hosts") || strings.Contains(t3Ctx, "Infrastructure status refreshed.") {
		t.Fatalf("turn3 context still contains revoked infra info: %s", t3Ctx)
	}
	if t3Parts[2].(map[string]any)["type"] != "image_url" {
		t.Fatalf("turn3 multimodal image_url was not preserved: %+v", t3Parts)
	}
}

func TestHermesAutonomousFullAccessExecutionLoop(t *testing.T) {
	var (
		mu     sync.Mutex
		rounds int
		seenFB string
	)
	fakeHermes := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/p/autoops/v1/chat/completions" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		var body struct {
			Messages []struct {
				Role    string `json:"role"`
				Content string `json:"content"`
			} `json:"messages"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		mu.Lock()
		rounds++
		round := rounds
		if round == 2 && len(body.Messages) > 0 {
			seenFB = body.Messages[len(body.Messages)-1].Content
		}
		mu.Unlock()

		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		var reply string
		if round == 1 {
			reply = `Saya akan menambahkan monitor uptime untuk api.nyxholm.dev sekarang. <nyxholm-action>{"module":"infra","action":"api","title":"Tambah monitor uptime","params":{"method":"POST","path":"/v1/uptime/monitors","body":{"name":"Auto Monitor","url":"https://api.nyxholm.dev/health","intervalSec":60}}}</nyxholm-action>`
		} else {
			reply = "Monitor uptime Auto Monitor sudah berhasil dibuat dan aktif di Nyxholm."
		}
		chunk, _ := json.Marshal(map[string]any{
			"id":      fmt.Sprintf("cmpl-%d", round),
			"choices": []map[string]any{{"delta": map[string]string{"content": reply}, "finish_reason": "stop"}},
		})
		_, _ = fmt.Fprintf(w, "data: %s\n\ndata: [DONE]\n\n", chunk)
	}))
	defer fakeHermes.Close()

	h := newHarness(t, true)
	_, access := h.onboard()
	hdr := bearer(access)
	grant := h.do("POST", "/v1/auth/stepup/begin?allowTrusted=true", nil, hdr)
	if grant.status != http.StatusCreated {
		t.Fatalf("stepup: %d", grant.status)
	}
	hdr["X-StepUp"] = grant.json(t)["token"].(string)

	created := h.do("POST", "/v1/hermes/profiles", map[string]any{
		"name":         "AutoOps",
		"slug":         "autoops",
		"baseUrl":      fakeHermes.URL,
		"apiKey":       "autoops-secret",
		"allowPrivate": true,
		"modules":      []string{"infra"},
	}, hdr)
	if created.status != http.StatusOK {
		t.Fatalf("create profile: %d %s", created.status, created.body)
	}
	profileID := created.json(t)["id"].(string)

	sess := h.do("POST", "/v1/hermes/profiles/"+profileID+"/sessions", map[string]any{"title": "Auto Test"}, hdr)
	if sess.status != http.StatusOK {
		t.Fatalf("create session: %d %s", sess.status, sess.body)
	}
	sid := sess.json(t)["id"].(string)

	// Start background run: Gateway should automatically execute the <nyxholm-action> and feed results back to Hermes!
	runRes := h.do("POST", "/v1/hermes/profiles/"+profileID+"/sessions/"+sid+"/run", map[string]any{
		"userMessage": map[string]any{"id": "u1", "role": "user", "content": "Tolong tambahkan monitor uptime untuk https://api.nyxholm.dev/health"},
		"chat": map[string]any{
			"messages": []map[string]string{{"role": "user", "content": "Tolong tambahkan monitor uptime untuk https://api.nyxholm.dev/health"}},
		},
	}, hdr)
	if runRes.status != http.StatusAccepted {
		t.Fatalf("start run: %d %s", runRes.status, runRes.body)
	}

	// Wait until final assistant reply is persisted in SQLite.
	deadline := time.Now().Add(5 * time.Second)
	var msgsBody string
	for time.Now().Before(deadline) {
		r := h.do("GET", "/v1/hermes/profiles/"+profileID+"/sessions/"+sid+"/messages", nil, hdr)
		msgsBody = string(r.body)
		if r.status == http.StatusOK && strings.Contains(msgsBody, "Auto Monitor sudah berhasil dibuat") {
			break
		}
		time.Sleep(25 * time.Millisecond)
	}
	if !strings.Contains(msgsBody, "Auto Monitor sudah berhasil dibuat") {
		t.Fatalf("did not receive final autonomous reply: %s", msgsBody)
	}
	if !strings.Contains(msgsBody, "nyxholm:infra") || !strings.Contains(msgsBody, "Tambah monitor uptime") {
		t.Fatalf("expected executed nyxholm:infra tool record in persisted message: %s", msgsBody)
	}

	mu.Lock()
	gotRounds, gotFB := rounds, seenFB
	mu.Unlock()
	if gotRounds != 2 {
		t.Fatalf("expected exactly 2 autonomous rounds (action + final answer), got %d", gotRounds)
	}
	if !strings.Contains(gotFB, "<nyxholm-action-results>") || !strings.Contains(gotFB, "HTTP 200") || !strings.Contains(gotFB, "Auto Monitor") {
		t.Fatalf("round 2 did not receive live action execution results: %s", gotFB)
	}

	// Verify the monitor was genuinely created inside Nyxholm's uptime store!
	mons := h.do("GET", "/v1/uptime/monitors", nil, hdr)
	if mons.status != http.StatusOK || !strings.Contains(string(mons.body), "Auto Monitor") {
		t.Fatalf("expected Auto Monitor to exist in /v1/uptime/monitors, got %d %s", mons.status, mons.body)
	}
}

func TestHermesTradingModuleScopedRealtimeAndExecution(t *testing.T) {
	var openedOrder map[string]any
	var modifiedSLTP map[string]any

	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.URL.Path == "/v1/trading/status":
			_, _ = w.Write([]byte(`{"mode":"demo_sim","instrument":"XAUUSD","exnessConnected":true,"marketFeedSource":"exness_ws","botState":"OFF","haltActive":false,"quote":{"bid":"2650.25","ask":"2650.45","spreadUsd":"0.20","spreadPoints":"20.00","ageMs":12,"isStale":false}}`))
		case r.URL.Path == "/v1/trading/account":
			_, _ = w.Write([]byte(`{"accountType":"raw_spread","leverage":1000,"balance":"10000.00","equity":"10050.00","freeMargin":"9900.00","floatingPnl":"50.00","realizedPnlToday":"0.00","dailyDrawdownPct":"0.00","openPositionsCount":1}`))
		case r.URL.Path == "/v1/trading/positions" && r.Method == http.MethodGet:
			_, _ = w.Write([]byte(`{"mode":"demo_sim","items":[{"id":"pos-1","side":"buy","volume":"0.05","openPrice":"2645.00","currentPrice":"2650.25","stopLoss":"2640.00","takeProfit":"2660.00","floatingPnl":"26.25","sltpOrderId":"ord-sltp-1"}]}`))
		case r.URL.Path == "/v1/trading/positions" && r.Method == http.MethodPost:
			_ = json.NewDecoder(r.Body).Decode(&openedOrder)
			w.WriteHeader(http.StatusAccepted)
			_, _ = w.Write([]byte(`{"mode":"demo_sim","operationId":"op-hermes-1","positionId":"pos-new","status":"confirmed"}`))
		case r.URL.Path == "/v1/trading/orders" && r.Method == http.MethodGet:
			_, _ = w.Write([]byte(`{"mode":"demo_sim","items":[]}`))
		case r.URL.Path == "/v1/trading/orders/ord-sltp-1" && r.Method == http.MethodPatch:
			_ = json.NewDecoder(r.Body).Decode(&modifiedSLTP)
			w.WriteHeader(http.StatusAccepted)
			_, _ = w.Write([]byte(`{"mode":"demo_sim","operationId":"op-sltp-1","orderId":"ord-sltp-1","status":"confirmed"}`))
		case r.URL.Path == "/v1/trading/risk-limits":
			_, _ = w.Write([]byte(`{"requireStopLoss":true,"maxLotPerTrade":"0.10","maxOpenPositions":2,"maxSpreadUsd":"0.35","maxSpreadPoints":"35.00","maxDailyDrawdownPct":"3.00","minSlDistanceUsd":"0.50","minSlDistancePoints":"50.00"}`))
		case r.URL.Path == "/v1/trading/bot/state":
			_, _ = w.Write([]byte(`{"state":"OFF","executionMode":"semi_auto"}`))
		case r.URL.Path == "/v1/trading/proposals":
			_, _ = w.Write([]byte(`{"items":[]}`))
		case r.URL.Path == "/v1/trading/history":
			_, _ = w.Write([]byte(`{"items":[]}`))
		case r.URL.Path == "/v1/trading/candles":
			_, _ = w.Write([]byte(`{"instrument":"XAUUSD","timeframe":"M15","items":[{"time":1764158400,"open":"2648.00","high":"2651.00","low":"2647.50","close":"2650.25"}]}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer engine.Close()

	h := newTradingHarness(t, engine.URL)
	_, access := h.onboard()
	hdr := bearer(access)
	grant := h.do("POST", "/v1/auth/stepup/begin?allowTrusted=true", nil, hdr)
	hdr["X-StepUp"] = grant.json(t)["token"].(string)

	// Profile A WITHOUT trading module -> must be denied 403
	pNoTrade := h.do("POST", "/v1/hermes/profiles", map[string]any{
		"name": "General", "slug": "general", "baseUrl": "http://127.0.0.1:8642",
		"apiKey": "k1", "allowPrivate": true, "modules": []string{"infra"},
	}, hdr)
	idNoTrade := pNoTrade.json(t)["id"].(string)
	denied := h.do("POST", "/v1/hermes/profiles/"+idNoTrade+"/module-actions", map[string]any{
		"module": "trading", "action": "trading_snapshot",
	}, hdr)
	if denied.status != http.StatusForbidden {
		t.Fatalf("expected 403 for profile without trading module, got %d %s", denied.status, denied.body)
	}

	// Profile B WITH trading module -> realtime snapshot + open position + modify SL/TP succeed
	pTrade := h.do("POST", "/v1/hermes/profiles", map[string]any{
		"name": "Gold Trader", "slug": "gold-trader", "baseUrl": "http://127.0.0.1:8642",
		"apiKey": "k2", "allowPrivate": true, "modules": []string{"trading"},
	}, hdr)
	idTrade := pTrade.json(t)["id"].(string)

	snap := h.do("POST", "/v1/hermes/profiles/"+idTrade+"/module-actions", map[string]any{
		"module": "trading", "action": "trading_snapshot", "params": map[string]any{"timeframe": "M15"},
	}, hdr)
	if snap.status != http.StatusOK || !strings.Contains(string(snap.body), "2650.25") {
		t.Fatalf("trading_snapshot failed: %d %s", snap.status, snap.body)
	}

	openRes := h.do("POST", "/v1/hermes/profiles/"+idTrade+"/module-actions", map[string]any{
		"module": "trading", "action": "trading_open_position",
		"params": map[string]any{"side": "buy", "volume": "0.02", "stopLoss": "2645.00", "takeProfit": "2660.00"},
	}, hdr)
	if openRes.status != http.StatusOK || openedOrder["side"] != "buy" || openedOrder["stopLoss"] != "2645.00" {
		t.Fatalf("trading_open_position failed: %d %s (opened=%v)", openRes.status, openRes.body, openedOrder)
	}

	modRes := h.do("POST", "/v1/hermes/profiles/"+idTrade+"/module-actions", map[string]any{
		"module": "trading", "action": "trading_modify_sltp",
		"params": map[string]any{"positionId": "pos-1", "stopLoss": "2642.00", "takeProfit": "2664.00"},
	}, hdr)
	if modRes.status != http.StatusOK || modifiedSLTP["stopLoss"] != "2642.00" || modifiedSLTP["takeProfit"] != "2664.00" {
		t.Fatalf("trading_modify_sltp failed: %d %s (mod=%v)", modRes.status, modRes.body, modifiedSLTP)
	}
}

func TestTradingInstrumentSwitchAndMultiInstrumentHermesActions(t *testing.T) {
	var (
		mu           sync.Mutex
		activeInst   = "BTCUSD"
		switchedBody map[string]any
		openedBody   map[string]any
		placedOrder  map[string]any
		createdSLTP  map[string]any
	)

	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		mu.Lock()
		inst := activeInst
		mu.Unlock()

		switch {
		case r.URL.Path == "/v1/trading/instrument" && r.Method == http.MethodPut:
			var body map[string]any
			_ = json.NewDecoder(r.Body).Decode(&body)
			mu.Lock()
			switchedBody = body
			if next, ok := body["instrument"].(string); ok && next != "" {
				activeInst = next
				inst = next
			}
			mu.Unlock()
			_ = json.NewEncoder(w).Encode(map[string]any{"instrument": inst, "mode": "demo_sim"})
		case r.URL.Path == "/v1/trading/status":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"mode": "demo_sim", "instrument": inst, "exnessConnected": true,
				"marketFeedSource": "exness_ws", "autopilotPhase": "off", "haltActive": false,
			})
		case r.URL.Path == "/v1/trading/account":
			_, _ = w.Write([]byte(`{"accountType":"raw_spread","leverage":1000,"balance":"10000.00","equity":"10000.00","freeMargin":"10000.00","floatingPnl":"0.00","realizedPnlToday":"0.00","dailyDrawdownPct":"0.00","openPositionsCount":0}`))
		case r.URL.Path == "/v1/trading/positions" && r.Method == http.MethodGet:
			_, _ = w.Write([]byte(`{"mode":"demo_sim","items":[{"id":"pos-no-sltp","side":"buy","volume":"0.01","openPrice":"95000.00","currentPrice":"95100.00","floatingPnl":"1.00","sltpOrderId":""}]}`))
		case r.URL.Path == "/v1/trading/positions" && r.Method == http.MethodPost:
			var body map[string]any
			_ = json.NewDecoder(r.Body).Decode(&body)
			mu.Lock()
			openedBody = body
			mu.Unlock()
			w.WriteHeader(http.StatusAccepted)
			_, _ = w.Write([]byte(`{"mode":"demo_sim","operationId":"op-1","positionId":"pos-btc","status":"confirmed"}`))
		case r.URL.Path == "/v1/trading/orders" && r.Method == http.MethodGet:
			_, _ = w.Write([]byte(`{"mode":"demo_sim","items":[]}`))
		case r.URL.Path == "/v1/trading/orders" && r.Method == http.MethodPost:
			var body map[string]any
			_ = json.NewDecoder(r.Body).Decode(&body)
			mu.Lock()
			if body["orderType"] == "sltp" {
				createdSLTP = body
			} else {
				placedOrder = body
			}
			mu.Unlock()
			w.WriteHeader(http.StatusAccepted)
			_, _ = w.Write([]byte(`{"mode":"demo_sim","operationId":"op-ord-1","orderId":"ord-1","status":"confirmed"}`))
		case r.URL.Path == "/v1/trading/risk-limits":
			_, _ = w.Write([]byte(`{"requireStopLoss":true,"maxLotPerTrade":"0.10","maxOpenPositions":2}`))
		case r.URL.Path == "/v1/trading/autopilot/state":
			_, _ = w.Write([]byte(`{"phase":"off","cyclesCount":0,"config":{"enabled":false}}`))
		case r.URL.Path == "/v1/trading/history":
			_, _ = w.Write([]byte(`{"items":[]}`))
		case r.URL.Path == "/v1/trading/candles":
			_ = json.NewEncoder(w).Encode(map[string]any{"instrument": inst, "timeframe": "M15", "items": []any{}})
		default:
			http.NotFound(w, r)
		}
	}))
	defer engine.Close()

	h := newTradingHarness(t, engine.URL)
	_, access := h.onboard()
	hdr := bearer(access)
	grant := h.do("POST", "/v1/auth/stepup/begin?allowTrusted=true", nil, hdr)
	hdr["X-StepUp"] = grant.json(t)["token"].(string)

	// 1. Direct PUT /v1/trading/instrument through Extra route
	methodNotAllowed := h.do("GET", "/v1/trading/instrument", nil, hdr)
	if methodNotAllowed.status != http.StatusMethodNotAllowed {
		t.Fatalf("expected 405 for GET /v1/trading/instrument, got %d %s", methodNotAllowed.status, methodNotAllowed.body)
	}
	badReq := h.do("PUT", "/v1/trading/instrument", nil, hdr)
	if badReq.status != http.StatusBadRequest {
		t.Fatalf("expected 400 for empty PUT /v1/trading/instrument, got %d %s", badReq.status, badReq.body)
	}
	sw := h.do("PUT", "/v1/trading/instrument", map[string]any{"instrument": "ETHUSD"}, hdr)
	if sw.status != http.StatusOK || !strings.Contains(string(sw.body), `"instrument":"ETHUSD"`) {
		t.Fatalf("PUT /v1/trading/instrument failed: %d %s", sw.status, sw.body)
	}
	mu.Lock()
	gotSwitched := switchedBody["instrument"]
	mu.Unlock()
	if gotSwitched != "ETHUSD" {
		t.Fatalf("expected upstream instrument=ETHUSD, got %v", gotSwitched)
	}

	// 2. Hermes profile with trading module: switch instrument via universal api, snapshot, and actions without hardcoded XAUUSD
	pTrade := h.do("POST", "/v1/hermes/profiles", map[string]any{
		"name": "Multi Trader", "slug": "multi-trader", "baseUrl": "http://127.0.0.1:8642",
		"apiKey": "k-multi", "allowPrivate": true, "modules": []string{"trading"},
	}, hdr)
	idTrade := pTrade.json(t)["id"].(string)

	hermesSwitch := h.do("POST", "/v1/hermes/profiles/"+idTrade+"/module-actions", map[string]any{
		"module": "trading", "action": "api",
		"params": map[string]any{"method": "PUT", "path": "/v1/trading/instrument", "body": map[string]any{"instrument": "BTCUSD"}},
	}, hdr)
	if hermesSwitch.status != http.StatusOK || !strings.Contains(string(hermesSwitch.body), `"ok":true`) {
		t.Fatalf("hermes PUT /v1/trading/instrument failed: %d %s", hermesSwitch.status, hermesSwitch.body)
	}

	snap := h.do("POST", "/v1/hermes/profiles/"+idTrade+"/module-actions", map[string]any{
		"module": "trading", "action": "trading_snapshot", "params": map[string]any{"timeframe": "M15"},
	}, hdr)
	if snap.status != http.StatusOK || !strings.Contains(string(snap.body), "BTC/USD") {
		t.Fatalf("expected BTC/USD in trading_snapshot summary, got %d %s", snap.status, snap.body)
	}

	// trading_open_position without explicit instrument must NOT inject XAUUSD
	openRes := h.do("POST", "/v1/hermes/profiles/"+idTrade+"/module-actions", map[string]any{
		"module": "trading", "action": "trading_open_position",
		"params": map[string]any{"side": "buy", "volume": "0.01", "stopLoss": "94000.00"},
	}, hdr)
	if openRes.status != http.StatusOK {
		t.Fatalf("trading_open_position failed: %d %s", openRes.status, openRes.body)
	}
	mu.Lock()
	_, hasOpenInst := openedBody["instrument"]
	mu.Unlock()
	if hasOpenInst {
		t.Fatalf("expected trading_open_position to omit instrument when not provided, got %+v", openedBody)
	}

	// trading_place_order without explicit instrument must NOT inject XAUUSD
	ordRes := h.do("POST", "/v1/hermes/profiles/"+idTrade+"/module-actions", map[string]any{
		"module": "trading", "action": "trading_place_order",
		"params": map[string]any{"orderType": "limit", "side": "buy", "volume": "0.01", "price": "93000.00"},
	}, hdr)
	if ordRes.status != http.StatusOK {
		t.Fatalf("trading_place_order failed: %d %s", ordRes.status, ordRes.body)
	}
	mu.Lock()
	_, hasOrdInst := placedOrder["instrument"]
	mu.Unlock()
	if hasOrdInst {
		t.Fatalf("expected trading_place_order to omit instrument when not provided, got %+v", placedOrder)
	}

	// trading_modify_sltp creating a new sltp order without explicit instrument must NOT inject XAUUSD
	sltpRes := h.do("POST", "/v1/hermes/profiles/"+idTrade+"/module-actions", map[string]any{
		"module": "trading", "action": "trading_modify_sltp",
		"params": map[string]any{"positionId": "pos-no-sltp", "stopLoss": "94500.00"},
	}, hdr)
	if sltpRes.status != http.StatusOK {
		t.Fatalf("trading_modify_sltp failed: %d %s", sltpRes.status, sltpRes.body)
	}
	mu.Lock()
	_, hasSLTPInst := createdSLTP["instrument"]
	mu.Unlock()
	if hasSLTPInst {
		t.Fatalf("expected trading_modify_sltp (new sltp order) to omit instrument when not provided, got %+v", createdSLTP)
	}
}

func TestTradingRiskLimitsInstrumentQueryAndHermesMultiInstrumentContext(t *testing.T) {
	var riskQueryInst string
	var capturedBody string

	fakeHermes := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		capturedBody = string(raw)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"cmpl-fx","model":"fx","choices":[{"message":{"role":"assistant","content":"ok"}}]}`))
	}))
	defer fakeHermes.Close()

	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.URL.Path == "/v1/trading/status":
			_, _ = w.Write([]byte(`{"mode":"demo_sim","instrument":"EURUSD","exnessConnected":true,"marketFeedSource":"exness_ws","realAccountConfigured":false,"autopilotPhase":"off","haltActive":false,"marketHours":{"instrument":"EURUSD","isOpen":true,"is24x7":false,"status":"open"},"quote":{"instrument":"EURUSD","bid":"1.08500","ask":"1.08512","spreadUsd":"0.00012","spreadPrice":"0.00012","spreadCostUsd":"0.12","spreadCostLot":"0.01","spreadPoints":"12","sourceTimestamp":"2026-12-11T14:00:00Z","observedAt":"2026-12-11T14:00:00Z","ageMs":15,"isStale":false}}`))
		case r.URL.Path == "/v1/trading/account":
			_, _ = w.Write([]byte(`{"accountType":"standard","leverage":2000,"balance":"100.00","equity":"100.00","freeMargin":"100.00","floatingPnl":"0.00","realizedPnlToday":"0.00","dailyDrawdownPct":"0.00","openPositionsCount":0}`))
		case r.URL.Path == "/v1/trading/positions":
			_, _ = w.Write([]byte(`{"mode":"demo_sim","items":[]}`))
		case r.URL.Path == "/v1/trading/orders":
			_, _ = w.Write([]byte(`{"mode":"demo_sim","items":[]}`))
		case r.URL.Path == "/v1/trading/risk-limits":
			riskQueryInst = r.URL.Query().Get("instrument")
			_, _ = w.Write([]byte(`{"requireStopLoss":true,"maxLotPerTrade":"0.01","maxOpenPositions":1,"maxDailyLossUsd":"7.50","maxQuoteAgeMs":5000,"maxRiskPerTradeUsd":"3.00","activeInstrument":"EURUSD","maxSpreadPrice":"0.00025","maxSpreadCostUsd":"0.25","allowPendingOrders":false}`))
		case r.URL.Path == "/v1/trading/autopilot/state":
			_, _ = w.Write([]byte(`{"phase":"off","cyclesCount":0,"config":{"enabled":false,"intervalSeconds":300,"activePositionIntervalSeconds":180,"fastProfitGuard":true,"autoExecutePlans":false,"allowOpenPosition":true,"allowModifySltp":true,"allowClosePosition":true,"allowPendingOrders":false}}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer engine.Close()

	h := newTradingHarness(t, engine.URL)
	_, access := h.onboard()
	hdr := bearer(access)
	grant := h.do("POST", "/v1/auth/stepup/begin?allowTrusted=true", nil, hdr)
	if grant.status != http.StatusCreated {
		t.Fatalf("stepup: %d %s", grant.status, grant.body)
	}
	hdr["X-StepUp"] = grant.json(t)["token"].(string)

	limRes := h.do("GET", "/v1/trading/risk-limits?instrument=BTCUSD", nil, hdr)
	if limRes.status != http.StatusOK || riskQueryInst != "BTCUSD" {
		t.Fatalf("expected GET /v1/trading/risk-limits?instrument=BTCUSD to forward query, status=%d query=%q body=%s", limRes.status, riskQueryInst, limRes.body)
	}

	pTrade := h.do("POST", "/v1/hermes/profiles", map[string]any{
		"name": "FX Desk", "slug": "fx-desk", "baseUrl": fakeHermes.URL,
		"apiKey": "k-fx", "allowPrivate": true, "modules": []string{"trading"},
	}, hdr)
	if pTrade.status != http.StatusOK {
		t.Fatalf("create hermes profile failed: %d %s", pTrade.status, pTrade.body)
	}
	idTrade := pTrade.json(t)["id"].(string)

	chatRes := h.do("POST", "/v1/hermes/profiles/"+idTrade+"/chat", map[string]any{
		"sessionId": "sess-fx-1",
		"messages":  []map[string]string{{"role": "user", "content": "cek status EURUSD"}},
	}, hdr)
	if chatRes.status != http.StatusOK {
		t.Fatalf("chat with module context failed: %d %s", chatRes.status, chatRes.body)
	}
	var parsed struct {
		Messages []struct {
			Content string `json:"content"`
		} `json:"messages"`
	}
	if err := json.Unmarshal([]byte(capturedBody), &parsed); err != nil {
		t.Fatalf("decode hermes request failed: %v (%s)", err, capturedBody)
	}
	var joined strings.Builder
	for _, m := range parsed.Messages {
		joined.WriteString(m.Content)
		joined.WriteByte('\n')
	}
	body := joined.String()
	for _, want := range []string{
		"marketOpen=true (open)",
		"Spread=0.00012 spreadCost=$0.12(@0.01)",
		"maxSpreadPrice=0.00025",
		"maxSpreadCostUsd=$0.25",
		"maxEntryDriftPrice=unset",
		"allowPendingOrders=false",
	} {
		if !strings.Contains(body, want) {
			t.Fatalf("expected %q in hermes module context, got:\n%s", want, body)
		}
	}
	if strings.Contains(body, "Spread=$0.00012") || strings.Contains(body, "maxEntryDrift=0.60") || strings.Contains(body, "maxEntryDriftPrice=0.60") {
		t.Fatalf("unexpected XAUUSD hardcoded formatting in EURUSD hermes context:\n%s", body)
	}
}
