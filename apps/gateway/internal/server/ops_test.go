package server

import (
	"context"
	"net/url"
	"strings"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
)

func TestAuditListPagingFilterAndAuth(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.signedIn()
	for i := 0; i < 3; i++ { // generate more audit rows: step-ups
		h.stepUp(va, access)
	}
	if r := h.sibling().do("GET", "/v1/audit", nil, nil); r.status != 401 {
		t.Fatalf("audit needs a session: %d", r.status)
	}
	all := h.do("GET", "/v1/audit?limit=100", nil, bearer(access)).json(t)
	items := all["items"].([]any)
	if len(items) < 4 || all["nextCursor"] != nil {
		t.Fatalf("all: %d items cursor=%v", len(items), all["nextCursor"])
	}
	first := items[0].(map[string]any)
	if first["actor"] != email || first["action"] == "" || first["outcome"] == "" {
		t.Fatalf("entry shape: %v", first)
	}

	// Page through two at a time and confirm we see every entry exactly once, newest first.
	var seen []string
	cursor := ""
	for i := 0; i < 20; i++ {
		path := "/v1/audit?limit=2"
		if cursor != "" {
			path += "&cursor=" + url.QueryEscape(cursor)
		}
		page := h.do("GET", path, nil, bearer(access)).json(t)
		for _, it := range page["items"].([]any) {
			seen = append(seen, it.(map[string]any)["id"].(string))
		}
		if page["nextCursor"] == nil {
			break
		}
		cursor = page["nextCursor"].(string)
	}
	if len(seen) != len(items) {
		t.Fatalf("paging saw %d entries, expected %d", len(seen), len(items))
	}
	uniq := map[string]bool{}
	for _, id := range seen {
		uniq[id] = true
	}
	if len(uniq) != len(seen) {
		t.Fatal("paging must not repeat entries")
	}

	filtered := h.do("GET", "/v1/audit?action="+url.QueryEscape(audit.ActionStepUp), nil, bearer(access)).json(t)["items"].([]any)
	if len(filtered) != 3 {
		t.Fatalf("filter: %d", len(filtered))
	}
	for _, bad := range []string{"!!!", "bm9wZQ", url.QueryEscape("MA:")} {
		if r := h.do("GET", "/v1/audit?cursor="+bad, nil, bearer(access)); r.status != 400 {
			t.Errorf("cursor %q: %d", bad, r.status)
		}
	}
	if r := h.do("GET", "/v1/audit?limit=1000", nil, bearer(access)); r.status != 400 {
		t.Fatalf("limit above 100 must be rejected: %d", r.status)
	}
}

func TestAuditFlushToDriveAndR2(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.signedIn()
	h.linkGoogle(access, "")
	n, err := h.wired.Flusher.Flush(context.Background())
	if err != nil || n == 0 {
		t.Fatalf("flush: n=%d err=%v", n, err)
	}
	month := time.Now().In(time.FixedZone("WIB", 7*3600)).Format("2006-01")
	drv := string(h.fake.Other["audit/"+month+".jsonl"])
	r2, _ := h.r2.Get(context.Background(), "audit/"+month+".jsonl")
	for name, body := range map[string]string{"drive": drv, "r2": string(r2)} {
		if !strings.Contains(body, audit.ActionPasskeyRegistered) || !strings.Contains(body, audit.ActionIntegrationLinked) {
			t.Fatalf("%s audit file: %q", name, body)
		}
		if strings.Contains(body, "refresh") || strings.Contains(body, "ya29") || strings.Contains(body, "1//") {
			t.Fatalf("%s audit file must never contain secrets: %q", name, body)
		}
	}
	if drv != string(r2) {
		t.Fatal("Drive and R2 copies must be identical")
	}
}

func statusMap(t *testing.T, h *harness, access string) map[string]map[string]any {
	t.Helper()
	r := h.do("GET", "/v1/system/status", nil, bearer(access))
	if r.status != 200 {
		t.Fatalf("status: %d %s", r.status, r.body)
	}
	body := r.json(t)
	out := map[string]map[string]any{}
	for _, c := range body["components"].([]any) {
		m := c.(map[string]any)
		out[m["id"].(string)] = m
	}
	if body["version"] == "" {
		t.Fatal("version")
	}
	return out
}

func TestSystemStatusReflectsConfigurationAndHealth(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.signedIn()
	if r := h.sibling().do("GET", "/v1/system/status", nil, nil); r.status != 401 {
		t.Fatalf("status needs a session: %d", r.status)
	}
	s := statusMap(t, h, access)
	for id, want := range map[string]string{"gateway": "ok", "sqlite": "ok", "google": "unconfigured", "drive": "unconfigured", "r2": "ok", "backup": "unconfigured", "audit": "ok"} {
		if s[id]["status"] != want {
			t.Errorf("%s = %v, want %s", id, s[id], want)
		}
	}

	h.linkGoogle(access, "")
	put := bearer(access)
	put["If-None-Match"] = "*"
	put["Content-Type"] = "application/octet-stream"
	h.do("PUT", "/v1/vault/bundle", bundle("A"), put)
	if s := statusMap(t, h, access); s["google"]["status"] != "ok" || s["drive"]["status"] != "ok" || s["backup"]["status"] != "degraded" {
		t.Fatalf("linked, no backup yet: %v", s)
	}
	h.do("POST", "/v1/vault/backup", nil, bearer(access))
	if s := statusMap(t, h, access); s["backup"]["status"] != "ok" {
		t.Fatalf("after backup: %v", s["backup"])
	}

	h.fake.RevokeGrant = true
	s = statusMap(t, h, access)
	if s["drive"]["status"] != "down" && s["drive"]["status"] != "unconfigured" {
		t.Fatalf("revoked grant must not look healthy: %v", s["drive"])
	}
	body := string(h.do("GET", "/v1/system/status", nil, bearer(access)).body)
	for _, leak := range []string{"invalid_grant", "ya29", "refresh", "token"} {
		if strings.Contains(strings.ToLower(body), leak) {
			t.Fatalf("status must not leak provider detail (%q): %s", leak, body)
		}
	}
}

func TestCheckTokensMarksRevokedGrantAndKeepsHealthyOnes(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.signedIn()
	h.linkGoogle(access, "")
	h.wired.CheckTokens(context.Background())
	if it := h.do("GET", "/v1/integrations", nil, bearer(access)).json(t)["items"].([]any)[0].(map[string]any); it["status"] != "ok" || it["checkedAt"] == nil {
		t.Fatalf("healthy: %v", it)
	}
	h.fake.RevokeGrant = true
	h.wired.CheckTokens(context.Background())
	if it := h.do("GET", "/v1/integrations", nil, bearer(access)).json(t)["items"].([]any)[0].(map[string]any); it["status"] != "revoked" {
		t.Fatalf("revoked: %v", it)
	}
	empty := newHarness(t, true)
	empty.wired.CheckTokens(context.Background()) // nothing linked: no panic
}
