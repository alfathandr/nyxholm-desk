package server

import (
	"strings"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx/sshtest"
)

func TestMonitoringThroughTheGateway(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	srv := sshtest.StartT(t, "pw")
	known := srv.Fingerprint()

	for _, p := range []string{"/v1/monitor/hosts", "/v1/uptime/monitors", "/v1/notifications", "/v1/push/key", "/v1/backups/sources", "/v1/domains/expiry"} {
		if r := h.do("GET", p, nil, nil); r.status != 401 {
			t.Fatalf("%s without a session: %d", p, r.status)
		}
	}
	body := map[string]any{"label": "box", "address": srv.Host, "hops": []any{hopBody(srv, "pw", known)}, "thresholds": map[string]any{"diskPct": 100}}
	if r := h.do("PUT", "/v1/monitor/hosts/h1", body, bearer(access)); r.status != 400 && r.status != 401 && r.status != 403 {
		t.Fatalf("registering needs step-up: %d", r.status)
	}
	hdr := bearer(access)
	hdr["X-StepUp"] = h.stepUp(va, access)
	// A hop without a trusted fingerprint is refused: monitoring never does TOFU.
	bad := map[string]any{"label": "box", "address": srv.Host, "hops": []any{hopBody(srv, "pw")}}
	if r := h.do("PUT", "/v1/monitor/hosts/h1", bad, hdr); r.status != 400 {
		t.Fatalf("unknown key: %d %s", r.status, r.body)
	}
	if r := h.do("PUT", "/v1/monitor/hosts/h1", body, hdr); r.status != 200 {
		t.Fatalf("register: %d %s", r.status, r.body)
	}
	var item map[string]any
	deadline := time.Now().Add(20 * time.Second)
	for time.Now().Before(deadline) {
		items := h.do("GET", "/v1/monitor/hosts", nil, bearer(access)).json(t)["items"].([]any)
		if len(items) == 1 {
			item = items[0].(map[string]any)
			if item["state"] == "ok" && item["sample"] != nil && item["disks"] != nil {
				break
			}
		}
		time.Sleep(200 * time.Millisecond)
	}
	if item == nil || item["state"] != "ok" {
		t.Fatalf("host never became healthy: %v", item)
	}
	if strings.Contains(string(h.do("GET", "/v1/monitor/hosts", nil, bearer(access)).body), "pw") {
		t.Fatal("credentials must never be returned")
	}
	if m := h.do("GET", "/v1/monitor/hosts/h1/metrics?range=24h", nil, bearer(access)).json(t)["items"].([]any); len(m) < 1 {
		t.Fatal("metrics")
	}
	if r := h.do("GET", "/v1/monitor/hosts/h1/metrics?range=1y", nil, bearer(access)); r.status != 400 {
		t.Fatalf("bad range: %d", r.status)
	}
	if r := h.do("GET", "/v1/monitor/hosts/nope/metrics", nil, bearer(access)); r.status != 404 {
		t.Fatalf("unknown host: %d", r.status)
	}
	// Actions: step-up gate, validated names, audit.
	if r := h.do("POST", "/v1/monitor/hosts/h1/services/nginx.service/restart", nil, bearer(access)); r.status == 200 {
		t.Fatal("service action without step-up")
	}
	if r := h.do("POST", "/v1/monitor/hosts/h1/services/a;rm/restart", nil, hdr); r.status != 400 {
		t.Fatalf("bad service name: %d", r.status)
	}
	if r := h.do("POST", "/v1/monitor/hosts/h1/services/nginx.service/mask", nil, hdr); r.status != 400 {
		t.Fatalf("unknown verb rejected by the contract: %d", r.status)
	}
	if r := h.do("POST", "/v1/monitor/hosts/h1/containers/web/restart", nil, hdr); r.status != 200 {
		t.Fatalf("container action: %d %s", r.status, r.body)
	}
	if au := string(h.do("GET", "/v1/audit?action=monitor.action", nil, bearer(access)).body); !strings.Contains(au, "monitor.action") {
		t.Fatalf("actions are audited: %s", au)
	}
	if r := h.do("GET", "/v1/monitor/hosts/h1/logs?kind=file&name=/etc/shadow", nil, bearer(access)); r.status != 400 {
		t.Fatalf("log kind allowlist: %d", r.status)
	}
	// Alerts config persists.
	if r := h.do("PUT", "/v1/monitor/hosts/h1/alerts", map[string]any{"thresholds": map[string]any{"diskPct": 80, "important": []string{"nginx"}}, "sslDomains": []string{"example.com"}}, bearer(access)); r.status != 200 {
		t.Fatalf("alerts: %d", r.status)
	}
	got := h.do("GET", "/v1/monitor/hosts/h1", nil, bearer(access)).json(t)
	if got["thresholds"].(map[string]any)["diskPct"].(float64) != 80 || got["sslDomains"].([]any)[0] != "example.com" {
		t.Fatalf("thresholds: %v", got)
	}
	if r := h.do("DELETE", "/v1/monitor/hosts/h1", nil, bearer(access)); r.status != 204 {
		t.Fatalf("disable: %d", r.status)
	}
	if items := h.do("GET", "/v1/monitor/hosts", nil, bearer(access)).json(t)["items"].([]any); len(items) != 0 {
		t.Fatal("removed")
	}
}

func TestUptimeBackupDomainAndNotificationEndpoints(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	b := bearer(access)
	for _, u := range []string{"ftp://x.com", "javascript:alert(1)", "https://u:p@x.com"} {
		if r := h.do("POST", "/v1/uptime/monitors", map[string]any{"name": "x", "url": u}, b); r.status != 400 {
			t.Fatalf("%s: %d", u, r.status)
		}
	}
	r := h.do("POST", "/v1/uptime/monitors", map[string]any{"name": "site", "url": "https://example.com", "enabled": false, "intervalMin": 15}, b)
	if r.status != 200 {
		t.Fatalf("create: %d %s", r.status, r.body)
	}
	id := r.json(t)["id"].(string)
	if r := h.do("PATCH", "/v1/uptime/monitors/"+id, map[string]any{"name": "renamed", "url": "https://example.org", "enabled": false}, b); r.status != 200 || r.json(t)["name"] != "renamed" {
		t.Fatalf("update: %d", r.status)
	}
	if items := h.do("GET", "/v1/uptime/monitors", nil, b).json(t)["items"].([]any); len(items) != 1 {
		t.Fatalf("list: %v", items)
	}
	if r := h.do("GET", "/v1/uptime/monitors/"+id+"/checks?range=7d", nil, b); r.status != 200 {
		t.Fatalf("checks: %d", r.status)
	}
	if r := h.do("DELETE", "/v1/uptime/monitors/"+id, nil, b); r.status != 204 {
		t.Fatalf("delete: %d", r.status)
	}
	// Backup sources (R2 is configured in the harness).
	if r := h.do("POST", "/v1/backups/sources", map[string]any{"name": "pg", "prefix": "backups/pg/", "schedule": "hourly"}, b); r.status != 200 {
		t.Fatalf("backup create: %d %s", r.status, r.body)
	}
	items := h.do("GET", "/v1/backups/sources", nil, b).json(t)["items"].([]any)
	if len(items) != 1 || items[0].(map[string]any)["status"] != "failed" {
		t.Fatalf("backup list: %v", items)
	}
	// Domains: a bad name is rejected; a failing RDAP lookup is not fatal.
	if r := h.do("POST", "/v1/domains/expiry", map[string]any{"domain": "bad..x"}, b); r.status != 400 {
		t.Fatalf("domain: %d", r.status)
	}
	// Push and notifications.
	if k := h.do("GET", "/v1/push/key", nil, b).json(t)["key"].(string); len(k) < 80 {
		t.Fatalf("vapid key: %q", k)
	}
	if r := h.do("POST", "/v1/push/subscribe", map[string]any{"endpoint": "http://insecure.example/x", "keys": map[string]any{"p256dh": "a", "auth": "b"}}, b); r.status != 400 {
		t.Fatalf("insecure push endpoint: %d", r.status)
	}
	if r := h.do("POST", "/v1/push/subscribe", map[string]any{"endpoint": "https://push.example/x", "keys": map[string]any{"p256dh": "a", "auth": "b"}}, b); r.status != 204 {
		t.Fatalf("subscribe: %d", r.status)
	}
	if r := h.do("DELETE", "/v1/push/subscribe", map[string]any{"endpoint": "https://push.example/x"}, b); r.status != 204 {
		t.Fatalf("unsubscribe: %d", r.status)
	}
	if r := h.do("PUT", "/v1/notifications/settings", map[string]any{"push": true, "email": false, "quietStart": 25, "quietEnd": 3}, b); r.status != 400 {
		t.Fatalf("quiet hours range: %d", r.status)
	}
	if r := h.do("PUT", "/v1/notifications/settings", map[string]any{"push": false, "email": false, "quietStart": 22, "quietEnd": 7}, b); r.status != 200 {
		t.Fatalf("settings: %d", r.status)
	}
	if s := h.do("GET", "/v1/notifications/settings", nil, b).json(t); s["quietStart"].(float64) != 22 || s["push"] != false {
		t.Fatalf("settings persisted: %v", s)
	}
	h.feat.Notif.Notify(t.Context(), "monitor", "danger", "T", "B", "x")
	nl := h.do("GET", "/v1/notifications", nil, b).json(t)
	if len(nl["items"].([]any)) != 2 || nl["unread"].(float64) != 2 { // the test notification plus the failed-backup alert
		t.Fatalf("notifications: %v", nl)
	}
	if r := h.do("POST", "/v1/notifications/read", map[string]any{}, b); r.status != 204 {
		t.Fatalf("read: %d", r.status)
	}
	if nl = h.do("GET", "/v1/notifications", nil, b).json(t); nl["unread"].(float64) != 0 {
		t.Fatalf("unread: %v", nl)
	}
}
