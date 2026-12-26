package server

import (
	"net/url"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
)

func TestAuditListPagingFilterAndAuth(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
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

func TestSystemStatusReportsUnconfiguredServices(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	got := statusMap(t, h, access)
	want := map[string]string{"gateway": "ok", "database": "ok", "whatsapp": "unconfigured", "hermes": "unconfigured", "trading": "unconfigured"}
	if len(got) != len(want) {
		t.Fatalf("components: %v", got)
	}
	for id, st := range want {
		if got[id]["status"] != st {
			t.Errorf("%s = %v, want %s", id, got[id]["status"], st)
		}
	}
	if r := h.sibling().do("GET", "/v1/system/status", nil, nil); r.status != 401 {
		t.Fatalf("status needs a session: %d", r.status)
	}
}
