package server

import (
	"bytes"
	"context"
	"crypto/ecdh"
	"crypto/rand"
	"encoding/base64"
	"errors"
	"net/http"
	"net/url"
	"strings"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/authtest"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/vaultsvc"
)

func bundle(tag string) []byte { return append([]byte("NYXV\x01"), []byte("....."+tag)...) }

// noRedirect returns a client that does not follow redirects, so the 302 Location can be inspected.
func (h *harness) raw(method, path string, body []byte, hdr map[string]string) (*http.Response, []byte) {
	h.t.Helper()
	req, _ := http.NewRequest(method, h.srv.URL+path, bytes.NewReader(body))
	req.Header.Set("Origin", appOr)
	for k, v := range hdr {
		req.Header.Set(k, v)
	}
	c := &http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	res, err := c.Do(req)
	if err != nil {
		h.t.Fatal(err)
	}
	defer func() { _ = res.Body.Close() }()
	var buf bytes.Buffer
	_, _ = buf.ReadFrom(res.Body)
	return res, buf.Bytes()
}

// linkGoogle runs the full OAuth dance against the fake and returns the callback redirect target.
func (h *harness) linkGoogle(access string, stepUp string) string {
	h.t.Helper()
	hdr := bearer(access)
	if stepUp != "" {
		hdr["X-StepUp"] = stepUp
	}
	start := h.do("POST", "/v1/integrations/google/start", map[string]string{"role": "primary"}, hdr)
	if start.status != 200 {
		h.t.Fatalf("start: %d %s", start.status, start.body)
	}
	u, _ := url.Parse(start.json(h.t)["url"].(string))
	if !strings.HasPrefix(u.String(), h.fake.AuthEndpoint()) {
		h.t.Fatalf("consent URL must point at Google: %s", u)
	}
	res, _ := h.raw("GET", "/v1/integrations/google/callback?code=good&state="+url.QueryEscape(u.Query().Get("state")), nil, nil)
	if res.StatusCode != 302 {
		h.t.Fatalf("callback must redirect, got %d", res.StatusCode)
	}
	return res.Header.Get("Location")
}

func (h *harness) signedIn() (*authtest.Authenticator, string) { return h.onboard() }

func TestLinkGoogleThenVaultBundleLifecycle(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.signedIn()

	if st := h.do("GET", "/v1/auth/status", nil, bearer(access)).json(t); st["googleLinked"] != false || st["vaultInitialized"] != false {
		t.Fatalf("before link: %v", st)
	}
	if r := h.do("GET", "/v1/vault/bundle", nil, bearer(access)); r.status != 409 || r.json(t)["code"] != "google_not_linked" {
		t.Fatalf("vault before link: %d %s", r.status, r.body)
	}

	if loc := h.linkGoogle(access, ""); loc != appOr+"/?linked=google" {
		t.Fatalf("redirect: %q", loc)
	}
	ints := h.do("GET", "/v1/integrations", nil, bearer(access)).json(t)["items"].([]any)
	if len(ints) != 1 {
		t.Fatalf("integrations: %v", ints)
	}
	it := ints[0].(map[string]any)
	if it["provider"] != "google" || it["status"] != "ok" || it["account"] != email {
		t.Fatalf("integration: %v", it)
	}
	if strings.Contains(string(h.do("GET", "/v1/integrations", nil, bearer(access)).body), "refresh") {
		t.Fatal("the integrations list must never expose tokens")
	}
	if r := h.do("GET", "/v1/vault/bundle", nil, bearer(access)); r.status != 404 || r.json(t)["code"] != "no_vault" {
		t.Fatalf("no vault yet: %d %s", r.status, r.body)
	}

	// First write, then conditional updates.
	put := func(data []byte, hdr map[string]string) resp {
		h2 := bearer(access)
		h2["Content-Type"] = "application/octet-stream"
		for k, v := range hdr {
			h2[k] = v
		}
		return h.do("PUT", "/v1/vault/bundle", data, h2)
	}
	r := put(bundle("1"), map[string]string{"If-None-Match": "*"})
	if r.status != 200 || r.header.Get("ETag") != `"1"` {
		t.Fatalf("first put: %d %s etag=%q", r.status, r.body, r.header.Get("ETag"))
	}
	if h.fake.Parents[0] != "appDataFolder" || !strings.HasPrefix(h.fake.LastQuery, "appDataFolder|") {
		t.Fatalf("must use appDataFolder only: parents=%v q=%q", h.fake.Parents, h.fake.LastQuery)
	}
	g := h.do("GET", "/v1/vault/bundle", nil, bearer(access))
	if g.status != 200 || !bytes.Equal(g.body, bundle("1")) || g.header.Get("ETag") != `"1"` || g.header.Get("Content-Type") != "application/octet-stream" {
		t.Fatalf("get: %d %q etag=%q", g.status, g.body, g.header.Get("ETag"))
	}
	if r := put(bundle("2"), map[string]string{"If-Match": `"1"`}); r.status != 200 || r.header.Get("ETag") != `"2"` {
		t.Fatalf("update: %d %s", r.status, r.body)
	}
	stale := put(bundle("3"), map[string]string{"If-Match": `"1"`})
	if stale.status != 412 || stale.json(t)["code"] != "stale_version" {
		t.Fatalf("stale: %d %s", stale.status, stale.body)
	}
	if !bytes.Equal(h.fake.FileData, bundle("2")) {
		t.Fatal("a stale write must not change Drive")
	}
	if r := put(bundle("4"), nil); r.status != 428 || r.json(t)["code"] != "precondition_required" {
		t.Fatalf("missing precondition: %d %s", r.status, r.body)
	}
	if r := put([]byte("not a vault at all"), map[string]string{"If-Match": `"2"`}); r.status != 400 {
		t.Fatalf("garbage: %d", r.status)
	}
	if st := h.do("GET", "/v1/auth/status", nil, bearer(access)).json(t); st["googleLinked"] != true || st["vaultInitialized"] != true {
		t.Fatalf("after link+write: %v", st)
	}
	rows, _ := h.st.ListAudit(context.Background(), db.ListAuditParams{PageLimit: 50})
	seen := map[string]bool{}
	for _, a := range rows {
		seen[a.Action+"/"+a.Outcome] = true
	}
	for _, want := range []string{audit.ActionIntegrationLinked + "/success", audit.ActionVaultWrite + "/success", audit.ActionVaultWrite + "/denied"} {
		if !seen[want] {
			t.Errorf("missing audit entry %s (have %v)", want, seen)
		}
	}
}

func TestOAuthCallbackRejectionsAreGenericRedirects(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.signedIn()
	cb := func(q string) string {
		res, _ := h.raw("GET", "/v1/integrations/google/callback?"+q, nil, nil)
		if res.StatusCode != 302 {
			t.Fatalf("callback must always redirect: %d", res.StatusCode)
		}
		return res.Header.Get("Location")
	}
	if loc := cb("error=access_denied"); loc != appOr+"/?link_error=denied" {
		t.Fatal(loc)
	}
	if loc := cb("code=good&state=forged"); loc != appOr+"/?link_error=state" {
		t.Fatal(loc)
	}
	if loc := cb("code=good"); loc != appOr+"/?link_error=denied" {
		t.Fatal(loc)
	}

	start := func() string {
		r := h.do("POST", "/v1/integrations/google/start", map[string]string{"role": "primary"}, bearer(access))
		u, _ := url.Parse(r.json(t)["url"].(string))
		return url.QueryEscape(u.Query().Get("state"))
	}
	h.fake.IDEmail = "stranger@example.com"
	if loc := cb("code=good&state=" + start()); loc != appOr+"/?link_error=account" {
		t.Fatal(loc)
	}
	if len(h.fake.Revoked) != 1 {
		t.Fatal("a stranger's grant must be revoked at Google")
	}
	h.fake.IDEmail = email
	h.fake.Scope = "openid email profile"
	if loc := cb("code=good&state=" + start()); loc != appOr+"/?link_error=scope" {
		t.Fatal(loc)
	}
	h.fake.Scope = "openid email profile https://www.googleapis.com/auth/drive.appdata"
	if loc := cb("code=bad-grant&state=" + start()); loc == appOr+"/?linked=google" {
		t.Fatal("must not link on a failed exchange")
	}
	if l := h.do("GET", "/v1/integrations", nil, bearer(access)).json(t)["items"].([]any); len(l) != 0 {
		t.Fatalf("nothing may be linked after failures: %v", l)
	}
	// Linking requires a session.
	if r := h.sibling().do("POST", "/v1/integrations/google/start", map[string]string{"role": "primary"}, nil); r.status != 401 {
		t.Fatalf("start without session: %d", r.status)
	}
}

func TestRelinkingNeedsStepUp(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.signedIn()
	h.linkGoogle(access, "")
	if r := h.do("POST", "/v1/integrations/google/start", map[string]string{"role": "primary"}, bearer(access)); r.status != 403 || r.json(t)["code"] != "step_up_required" {
		t.Fatalf("relink without step-up: %d %s", r.status, r.body)
	}
	if loc := h.linkGoogle(access, h.stepUp(va, access)); !strings.Contains(loc, "linked=google") {
		t.Fatalf("relink with step-up: %s", loc)
	}
	if l := h.do("GET", "/v1/integrations", nil, bearer(access)).json(t)["items"].([]any); len(l) != 1 {
		t.Fatal("relinking replaces, not duplicates")
	}
}

func TestRevokedGoogleGrantIsReportedAndMarked(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.signedIn()
	h.linkGoogle(access, "")
	h.fake.RevokeGrant = true
	r := h.do("GET", "/v1/vault/bundle", nil, bearer(access))
	if r.status != 409 || r.json(t)["code"] != "google_reconnect_required" {
		t.Fatalf("revoked grant: %d %s", r.status, r.body)
	}
	if it := h.do("GET", "/v1/integrations", nil, bearer(access)).json(t)["items"].([]any)[0].(map[string]any); it["status"] != "revoked" {
		t.Fatalf("integration must be marked revoked: %v", it)
	}
	if r := h.do("GET", "/v1/vault/bundle", nil, bearer(access)); r.status != 409 || r.json(t)["code"] != "google_not_linked" {
		t.Fatalf("subsequent calls must not hammer Google: %d %s", r.status, r.body)
	}
}

func TestBackupToR2ListAndDownload(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.signedIn()
	h.linkGoogle(access, "")
	hdr := bearer(access)
	if r := h.do("POST", "/v1/vault/backup", nil, hdr); r.status != 404 || r.json(t)["code"] != "no_vault" {
		t.Fatalf("backup before vault: %d %s", r.status, r.body)
	}
	put := bearer(access)
	put["If-None-Match"] = "*"
	put["Content-Type"] = "application/octet-stream"
	if r := h.do("PUT", "/v1/vault/bundle", bundle("A"), put); r.status != 200 {
		t.Fatalf("put: %d %s", r.status, r.body)
	}
	b := h.do("POST", "/v1/vault/backup", nil, hdr)
	if b.status != 200 {
		t.Fatalf("backup: %d %s", b.status, b.body)
	}
	key := b.json(t)["key"].(string)
	if len(key) != 10 {
		t.Fatalf("daily key: %q", key)
	}
	list := h.do("GET", "/v1/vault/backups", nil, hdr).json(t)["items"].([]any)
	if len(list) != 2 { // daily + monthly
		t.Fatalf("backups: %v", list)
	}
	g := h.do("GET", "/v1/vault/backups/"+key, nil, hdr)
	if g.status != 200 || !bytes.Equal(g.body, bundle("A")) {
		t.Fatalf("download: %d %q", g.status, g.body)
	}
	if r := h.do("GET", "/v1/vault/backups/2020-01-01", nil, hdr); r.status != 404 {
		t.Fatalf("missing backup: %d", r.status)
	}
	if r := h.do("GET", "/v1/vault/backups/not-a-date", nil, hdr); r.status != 400 {
		t.Fatalf("invalid key must be rejected by the contract: %d", r.status)
	}
}

func TestEscrowRestoreOnFreshGateway(t *testing.T) {
	// 1) Old gateway: link Google, register the escrow key, collect sealed blobs, write a vault.
	old := newHarness(t, true)
	va, access := old.signedIn()
	old.linkGoogle(access, "")
	kp, _ := ecdh.X25519().GenerateKey(rand.Reader)
	enc := base64.RawURLEncoding

	step := func(h *harness, va *authtest.Authenticator, acc string) map[string]string {
		return map[string]string{"Authorization": "Bearer " + acc, "X-StepUp": h.stepUp(va, acc)}
	}
	if r := old.do("PUT", "/v1/integrations/escrow-key", map[string]string{"publicKey": "bad"}, step(old, va, access)); r.status != 400 {
		t.Fatalf("bad key: %d %s", r.status, r.body)
	}
	if r := old.do("PUT", "/v1/integrations/escrow-key", map[string]string{"publicKey": enc.EncodeToString(kp.PublicKey().Bytes())}, bearer(access)); r.status != 400 && r.status != 403 {
		t.Fatalf("escrow key without step-up must be refused: %d", r.status)
	}
	if r := old.do("PUT", "/v1/integrations/escrow-key", map[string]string{"publicKey": enc.EncodeToString(kp.PublicKey().Bytes())}, step(old, va, access)); r.status != 204 {
		t.Fatalf("register escrow key: %d %s", r.status, r.body)
	}
	blobs := old.do("GET", "/v1/integrations/escrow-blobs", nil, bearer(access)).json(t)["items"].([]any)
	if len(blobs) != 1 {
		t.Fatalf("blobs: %v", blobs)
	}
	put := bearer(access)
	put["If-None-Match"] = "*"
	put["Content-Type"] = "application/octet-stream"
	if r := old.do("PUT", "/v1/vault/bundle", bundle("persisted-in-drive"), put); r.status != 200 {
		t.Fatalf("put: %d", r.status)
	}

	// 2) Fresh VPS: new database and a DIFFERENT KEK, same Google/Drive (data lives there). The vault bundle in
	// Drive survives; the refresh token must come back from the escrow blobs.
	fresh2 := newHarnessWithFake(t, old.fake, 0x42)
	va2, access2 := fresh2.signedIn()
	if r := fresh2.do("GET", "/v1/vault/bundle", nil, bearer(access2)); r.status != 409 || r.json(t)["code"] != "google_not_linked" {
		t.Fatalf("fresh gateway has no token yet: %d %s", r.status, r.body)
	}
	restoreBody := map[string]any{"escrowPrivateKey": enc.EncodeToString(kp.Bytes()), "blobs": blobs}
	if r := fresh2.do("POST", "/v1/integrations/restore", restoreBody, bearer(access2)); r.status != 400 && r.status != 403 {
		t.Fatalf("restore without step-up must be refused: %d", r.status)
	}
	wrong, _ := ecdh.X25519().GenerateKey(rand.Reader)
	bad := map[string]any{"escrowPrivateKey": enc.EncodeToString(wrong.Bytes()), "blobs": blobs}
	if r := fresh2.do("POST", "/v1/integrations/restore", bad, step(fresh2, va2, access2)); r.status != 400 || r.json(t)["code"] != "restore_failed" {
		t.Fatalf("wrong escrow key: %d %s", r.status, r.body)
	}
	r := fresh2.do("POST", "/v1/integrations/restore", restoreBody, step(fresh2, va2, access2))
	if r.status != 200 || r.json(t)["restored"] != float64(1) {
		t.Fatalf("restore: %d %s", r.status, r.body)
	}
	g := fresh2.do("GET", "/v1/vault/bundle", nil, bearer(access2))
	if g.status != 200 || !bytes.Equal(g.body, bundle("persisted-in-drive")) {
		t.Fatalf("after restore the vault must load from Drive using the restored token: %d %q", g.status, g.body)
	}
}

func TestDisconnectIntegrationRevokesAtGoogle(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.signedIn()
	h.linkGoogle(access, "")
	id := h.do("GET", "/v1/integrations", nil, bearer(access)).json(t)["items"].([]any)[0].(map[string]any)["id"].(string)
	if r := h.do("DELETE", "/v1/integrations/"+id, nil, bearer(access)); r.status != 400 && r.status != 403 {
		t.Fatalf("disconnect without step-up: %d", r.status)
	}
	hdr := map[string]string{"Authorization": "Bearer " + access, "X-StepUp": h.stepUp(va, access)}
	if r := h.do("DELETE", "/v1/integrations/00000000-0000-4000-8000-000000000000", nil, hdr); r.status != 404 {
		t.Fatalf("unknown id: %d", r.status)
	}
	if r := h.do("DELETE", "/v1/integrations/"+id, nil, hdr); r.status != 204 {
		t.Fatalf("disconnect: %d %s", r.status, r.body)
	}
	if len(h.fake.Revoked) != 1 || h.fake.Revoked[0] != "1//the-refresh-token" {
		t.Fatalf("grant must be revoked at Google: %v", h.fake.Revoked)
	}
	if l := h.do("GET", "/v1/integrations", nil, bearer(access)).json(t)["items"].([]any); len(l) != 0 {
		t.Fatal("record removed")
	}
}

func TestHIBPProxyOnlyAcceptsFiveHexChars(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.signedIn()
	r := h.do("GET", "/v1/hibp/range/5BAA6", nil, bearer(access))
	if r.status != 200 || !strings.Contains(string(r.body), "1E4C9B93F3F0682250B6CF8331B7EE68FD8") || !strings.HasPrefix(r.header.Get("Content-Type"), "text/plain") {
		t.Fatalf("range: %d %q %s", r.status, r.body, r.header.Get("Content-Type"))
	}
	for _, bad := range []string{"5BAA", "5BAA6X", "ZZZZZ"} {
		if r := h.do("GET", "/v1/hibp/range/"+bad, nil, bearer(access)); r.status != 400 {
			t.Errorf("%s: %d", bad, r.status)
		}
	}
	if r := h.sibling().do("GET", "/v1/hibp/range/5BAA6", nil, nil); r.status != 401 {
		t.Fatalf("hibp proxy needs a session: %d", r.status)
	}
	h.hibp.Close()
	if r := h.do("GET", "/v1/hibp/range/ABCDE", nil, bearer(access)); r.status != 502 {
		t.Fatalf("upstream down: %d", r.status)
	}
}

func TestVaultErrorMappingCoversEverySentinel(t *testing.T) {
	cases := map[error]int{
		vaultsvc.ErrNotFound: 404, vaultsvc.ErrNotLinked: 409, vaultsvc.ErrReconnect: 409, vaultsvc.ErrConflict: 412,
		vaultsvc.ErrPrecond: 428, vaultsvc.ErrInvalid: 400, vaultsvc.ErrBadKey: 400, vaultsvc.ErrNoBackup: 503,
	}
	for in, want := range cases {
		var pe *problem.Error
		if !errors.As(vaultErr(in), &pe) || pe.Status != want {
			t.Errorf("%v -> %v, want %d", in, vaultErr(in), want)
		}
	}
	other := errors.New("boom")
	if vaultErr(other) != other {
		t.Fatal("unknown errors pass through to the generic 500 handler")
	}
}

func TestAuthStatusReportsEscrowRegistration(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.signedIn()
	if st := h.do("GET", "/v1/auth/status", nil, bearer(access)).json(t); st["escrowRegistered"] != false {
		t.Fatalf("fresh gateway: %v", st)
	}
	kp, _ := ecdh.X25519().GenerateKey(rand.Reader)
	hdr := map[string]string{"Authorization": "Bearer " + access, "X-StepUp": h.stepUp(va, access)}
	if r := h.do("PUT", "/v1/integrations/escrow-key", map[string]string{"publicKey": base64.RawURLEncoding.EncodeToString(kp.PublicKey().Bytes())}, hdr); r.status != 204 {
		t.Fatalf("register: %d", r.status)
	}
	if st := h.do("GET", "/v1/auth/status", nil, bearer(access)).json(t); st["escrowRegistered"] != true {
		t.Fatalf("after registration: %v", st)
	}
}

func TestVaultAttachmentsAreOpaqueSizedAndOwnedByTheSession(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	h.linkGoogle(access, "")
	id := "0192f3d0-7b1c-7000-8000-0123456789ab"
	oct := map[string]string{"Authorization": "Bearer " + access, "Content-Type": "application/octet-stream"}
	blob := bytes.Repeat([]byte{0xAB}, 5000)
	if res, _ := h.raw("PUT", "/v1/vault/attachments/"+id, blob, map[string]string{"Content-Type": "application/octet-stream"}); res.StatusCode != 401 {
		t.Fatalf("no session: %d", res.StatusCode)
	}
	if res, body := h.raw("PUT", "/v1/vault/attachments/"+id, blob, oct); res.StatusCode != 204 {
		t.Fatalf("put: %d %s", res.StatusCode, body)
	}
	res, got := h.raw("GET", "/v1/vault/attachments/"+id, nil, bearer(access))
	if res.StatusCode != 200 || !bytes.Equal(got, blob) {
		t.Fatalf("get: %d", res.StatusCode)
	}
	if res, _ := h.raw("PUT", "/v1/vault/attachments/"+id, append(blob, 1), oct); res.StatusCode != 204 {
		t.Fatal("replace")
	}
	if res, _ := h.raw("PUT", "/v1/vault/attachments/"+id, make([]byte, 10<<20+2048), oct); res.StatusCode != 413 {
		t.Fatalf("oversized: %d", res.StatusCode)
	}
	if res, _ := h.raw("PUT", "/v1/vault/attachments/not-a-uuid", blob, oct); res.StatusCode != 400 {
		t.Fatalf("bad id: %d", res.StatusCode)
	}
	if res, _ := h.raw("DELETE", "/v1/vault/attachments/"+id, nil, bearer(access)); res.StatusCode != 204 {
		t.Fatal("delete")
	}
	if res, _ := h.raw("GET", "/v1/vault/attachments/"+id, nil, bearer(access)); res.StatusCode != 404 {
		t.Fatalf("gone: %d", res.StatusCode)
	}
}
