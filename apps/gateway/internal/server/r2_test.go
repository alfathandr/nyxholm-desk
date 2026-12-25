package server

import (
	"strings"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/cfx/cffake"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/r2x/r2fake"
)

func TestR2ObjectBrowserThroughTheGateway(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	const tok = "cf-e2e-token-0123456789abcdef"
	cf := cffake.New(tok)
	t.Cleanup(cf.Close)
	h.feat.CF.Base = cf.URL
	r2 := r2fake.New()
	t.Cleanup(r2.Close)
	h.feat.R2.EndpointOverride = r2.URL
	hdr := bearer(access)
	su := bearer(access)
	su["X-StepUp"] = h.stepUp(va, access)
	add := h.do("POST", "/v1/cloudflare/accounts", map[string]any{"label": "P", "token": tok}, su)
	id := add.json(t)["id"].(string)
	base := "/v1/cloudflare/" + id + "/s3/"
	acct := "0123456789abcdef0123456789abcdef"
	b := base + acct + "/assets/"

	if r := h.do("GET", b+"list", nil, hdr); r.status != 409 {
		t.Fatalf("without keys: %d", r.status)
	}
	if r := h.do("PUT", base+"keys", map[string]any{"accessKeyId": "AKIAEXAMPLEEXAMPLE0", "secret": strings.Repeat("s", 40)}, hdr); r.status != 403 {
		t.Fatalf("saving keys needs step-up: %d", r.status)
	}
	su["X-StepUp"] = h.stepUp(va, access)
	if r := h.do("PUT", base+"keys", map[string]any{"accessKeyId": "AKIAEXAMPLEEXAMPLE0", "secret": strings.Repeat("s", 40)}, su); r.status != 204 {
		t.Fatalf("keys: %d %s", r.status, r.body)
	}
	if k := h.do("GET", base+"keys", nil, hdr); strings.Contains(string(k.body), "sssss") || k.json(t)["configured"] != true {
		t.Fatalf("keys status: %s", k.body)
	}
	if l := h.do("GET", b+"list", nil, hdr); l.status != 200 || !strings.Contains(string(l.body), "docs/") || !strings.Contains(string(l.body), "logo.png") {
		t.Fatalf("list: %d %s", l.status, l.body)
	}
	// Inline preview only for safe types; others download.
	if o := h.do("GET", b+"object?key=readme.txt", nil, hdr); o.status != 200 || string(o.body) != "hello r2" {
		t.Fatalf("object: %d %s", o.status, o.body)
	}
	if r2.Data("assets", "logo.png") == nil {
		t.Fatal("seed missing")
	}
	if r := h.do("POST", b+"copy", map[string]any{"from": "docs/a.md", "to": "docs/z.md", "move": true}, hdr); r.status != 204 {
		t.Fatalf("move: %d", r.status)
	}
	if r := h.do("POST", b+"delete", map[string]any{"keys": []string{"docs/b.md"}}, hdr); r.status != 403 {
		t.Fatalf("delete needs step-up: %d", r.status)
	}
	su["X-StepUp"] = h.stepUp(va, access)
	if r := h.do("POST", b+"delete", map[string]any{"keys": []string{"docs/b.md"}}, su); r.status != 200 {
		t.Fatalf("delete: %d %s", r.status, r.body)
	}
	if r := h.do("POST", b+"presign", map[string]any{"key": "logo.png", "method": "GET", "expiresSec": 3600}, hdr); r.status != 403 {
		t.Fatalf("presign needs step-up: %d", r.status)
	}
	su["X-StepUp"] = h.stepUp(va, access)
	if r := h.do("POST", b+"presign", map[string]any{"key": "logo.png", "method": "GET", "expiresSec": 3600}, su); r.status != 200 || !strings.Contains(string(r.body), "X-Amz-Signature") {
		t.Fatalf("presign: %d %s", r.status, r.body)
	}
	if r := h.do("POST", b+"presign", map[string]any{"key": "logo.png", "method": "GET", "expiresSec": 5}, su); r.status != 400 {
		t.Fatalf("short expiry: %d", r.status)
	}
	// Multipart upload with a resume check.
	up := h.do("POST", b+"mpu", map[string]any{"key": "u/big.bin"}, hdr).json(t)["uploadId"].(string)
	if r := h.do("PUT", b+"mpu/"+up+"/1?key=u/big.bin", nil, hdr); r.status != 400 {
		t.Fatalf("empty part: %d", r.status)
	}
	if got := h.do("GET", b+"mpu/"+up+"?key=u/big.bin", nil, hdr); got.status != 200 || !strings.Contains(string(got.body), `"parts":[]`) {
		t.Fatalf("parts: %d %s", got.status, got.body)
	}
	if r := h.do("GET", base+"keys", nil, nil); r.status != 401 {
		t.Fatalf("session required: %d", r.status)
	}
}
