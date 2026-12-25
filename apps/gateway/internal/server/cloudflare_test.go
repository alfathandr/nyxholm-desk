package server

import (
	"strings"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/cfx/cffake"
)

func TestCloudflareThroughTheGateway(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	const tok = "cf-e2e-token-0123456789abcdef"
	fake := cffake.New(tok)
	t.Cleanup(fake.Close)
	h.feat.CF.Base = fake.URL

	if r := h.do("GET", "/v1/cloudflare/accounts", nil, nil); r.status != 401 {
		t.Fatalf("session required: %d", r.status)
	}
	if r := h.do("POST", "/v1/cloudflare/accounts", map[string]any{"label": "P", "token": tok}, bearer(access)); r.status != 403 {
		t.Fatalf("adding a token needs step-up: %d", r.status)
	}
	hdr := bearer(access)
	hdr["X-StepUp"] = h.stepUp(va, access)
	if r := h.do("POST", "/v1/cloudflare/accounts", map[string]any{"label": "P", "token": "wrong-token-0123456789abcdef"}, hdr); r.status != 400 {
		t.Fatalf("bad token: %d %s", r.status, r.body)
	}
	added := h.do("POST", "/v1/cloudflare/accounts", map[string]any{"label": "Personal", "token": tok}, hdr)
	if added.status != 200 {
		t.Fatalf("add: %d %s", added.status, added.body)
	}
	id := added.json(t)["id"].(string)
	if strings.Contains(string(h.do("GET", "/v1/cloudflare/accounts", nil, bearer(access)).body), tok) {
		t.Fatal("the token must never be returned")
	}

	api := "/v1/cloudflare/" + id + "/api"
	zones := h.do("GET", api+"/zones", nil, bearer(access))
	if zones.status != 200 || !strings.Contains(string(zones.body), "example.com") {
		t.Fatalf("zones: %d %s", zones.status, zones.body)
	}
	zid := fake.ZoneID("example.com")
	// DNS create is recorded in the audit log with type, name and content.
	rec := h.do("POST", api+"/zones/"+zid+"/dns_records", map[string]any{"type": "TXT", "name": "_probe.example.com", "content": "v=test"}, bearer(access))
	if rec.status != 200 {
		t.Fatalf("create record: %d %s", rec.status, rec.body)
	}
	rid := rec.json(t)["result"].(map[string]any)["id"].(string)
	audit := string(h.do("GET", "/v1/audit?limit=100", nil, bearer(access)).body)
	if !strings.Contains(audit, "cloudflare.change") || !strings.Contains(audit, "_probe.example.com") {
		t.Fatalf("audit must record the DNS change: %s", audit)
	}
	// Deleting needs step-up; a refused path never reaches Cloudflare.
	if r := h.do("DELETE", api+"/zones/"+zid+"/dns_records/"+rid, nil, bearer(access)); r.status != 403 {
		t.Fatalf("delete needs step-up: %d", r.status)
	}
	hdr["X-StepUp"] = h.stepUp(va, access)
	if r := h.do("DELETE", api+"/zones/"+zid+"/dns_records/"+rid, nil, hdr); r.status != 200 {
		t.Fatalf("delete with step-up: %d %s", r.status, r.body)
	}
	if r := h.do("DELETE", api+"/zones/"+zid, nil, hdr); r.status != 403 {
		t.Fatalf("zone deletion is not allowed at all: %d", r.status)
	}
	if r := h.do("GET", api+"/user", nil, bearer(access)); r.status != 403 {
		t.Fatalf("unlisted path: %d", r.status)
	}
	if r := h.do("GET", "/v1/cloudflare/nope/api/zones", nil, bearer(access)); r.status != 404 {
		t.Fatalf("unknown account: %d", r.status)
	}
	for _, q := range fake.Requests() {
		if q == "DELETE /zones/"+zid || strings.Contains(q, "/user") && !strings.Contains(q, "tokens/verify") {
			t.Fatalf("forbidden call reached Cloudflare: %s", q)
		}
	}
	if r := h.do("DELETE", "/v1/cloudflare/accounts/"+id, nil, bearer(access)); r.status != 403 {
		t.Fatalf("removing a token needs step-up: %d", r.status)
	}
	hdr["X-StepUp"] = h.stepUp(va, access)
	if r := h.do("DELETE", "/v1/cloudflare/accounts/"+id, nil, hdr); r.status != 204 {
		t.Fatalf("remove: %d", r.status)
	}
}
