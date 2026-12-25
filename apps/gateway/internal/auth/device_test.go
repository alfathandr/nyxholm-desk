package auth

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/go-webauthn/webauthn/protocol"
	"github.com/go-webauthn/webauthn/webauthn"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/authtest"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/config"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

func newDeviceTestService(t *testing.T) (*Service, *authtest.Authenticator) {
	t.Helper()
	st := memStore(t)
	toks, err := NewTokens(bytes.Repeat([]byte{0x42}, 32))
	if err != nil {
		t.Fatal(err)
	}
	pks, err := NewPasskeys(st, rpID, origin, ownerEmail)
	if err != nil {
		t.Fatal(err)
	}
	va, _ := registered(t, pks)
	log := slog.New(slog.DiscardHandler)
	svc := &Service{
		Cfg:      &config.Config{AccessDisabled: true, AllowedEmail: ownerEmail},
		Tokens:   toks,
		Sessions: NewSessions(st, toks),
		Passkeys: pks,
		Lockout:  NewLockout(st),
		Audit:    audit.New(st, log),
		Log:      log,
	}
	return svc, va
}

func doDeviceReq(t *testing.T, h http.Handler, method, path string, body any, headers map[string]string) (*httptest.ResponseRecorder, map[string]any) {
	t.Helper()
	var rdr io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			t.Fatal(err)
		}
		rdr = bytes.NewReader(raw)
	}
	req := httptest.NewRequest(method, path, rdr)
	req.Header.Set("User-Agent", "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Zen/1.19 Firefox/140.0")
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	var out map[string]any
	if rec.Body.Len() > 0 {
		_ = json.Unmarshal(rec.Body.Bytes(), &out)
	}
	return rec, out
}

func TestBeginAssertionStripsRestrictiveTransports(t *testing.T) {
	ctx := context.Background()
	p := newPasskeys(t)
	va, rowID := registered(t, p)

	// Simulate a credential registered via Chrome QR code (hybrid-only transport).
	rows, err := p.st.ListPasskeys(ctx)
	if err != nil || len(rows) != 1 {
		t.Fatalf("list: %v", err)
	}
	var stored webauthn.Credential
	if err := json.Unmarshal(rows[0].Credential, &stored); err != nil {
		t.Fatal(err)
	}
	stored.Transport = []protocol.AuthenticatorTransport{protocol.Hybrid}
	rawCred, err := json.Marshal(stored)
	if err != nil {
		t.Fatal(err)
	}
	if err := p.st.UpdatePasskeyCredential(ctx, db.UpdatePasskeyCredentialParams{
		Credential: rawCred,
		LastUsedAt: sql.NullInt64{},
		ID:         rowID,
	}); err != nil {
		t.Fatal(err)
	}

	opts, _, err := p.BeginAssertion(ctx, KindLogin)
	if err != nil {
		t.Fatal(err)
	}
	_, rawOpts := authtest.ChallengeOf(t, opts)
	if !bytes.Contains(rawOpts, []byte(authtest.B64(va.CredID))) {
		t.Fatalf("expected credential ID in allowCredentials: %s", rawOpts)
	}
	if bytes.Contains(rawOpts, []byte(`"transports"`)) {
		t.Fatalf("allowCredentials must omit restrictive transports so Firefox/Zen extensions can answer: %s", rawOpts)
	}
}

func TestCrossDeviceLoginQRAndCodeFlow(t *testing.T) {
	svc, va := newDeviceTestService(t)
	h := svc.AccessGate(svc.DeviceAuthHandler())

	// 1. Zen Browser starts a cross-device login with rememberDevice=true.
	rec, start := doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/start", map[string]any{
		"purpose":        "login",
		"rememberDevice": true,
	}, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("start status=%d body=%s", rec.Code, rec.Body.String())
	}
	reqID := start["requestId"].(string)
	pollKey := start["pollKey"].(string)
	approveKey := start["approveKey"].(string)
	userCode := start["userCode"].(string)
	if start["deviceSummary"] != "Zen Browser · Linux" {
		t.Fatalf("unexpected deviceSummary: %v", start["deviceSummary"])
	}

	// 2. Polling before approval returns pending; wrong pollKey is rejected 401.
	badRec, _ := doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/poll", map[string]any{
		"requestId": reqID,
		"pollKey":   "wrong-secret",
	}, nil)
	if badRec.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401 for wrong pollKey, got %d", badRec.Code)
	}
	rec, pollPending := doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/poll", map[string]any{
		"requestId": reqID,
		"pollKey":   pollKey,
	}, nil)
	if rec.Code != http.StatusOK || pollPending["status"] != "pending" {
		t.Fatalf("expected pending, got %d %v", rec.Code, pollPending)
	}

	// 3. Phone inspects request via QR token AND via manual code (lowercased without dash).
	rec, info := doDeviceReq(t, h, http.MethodGet, "/v1/auth/device/info?t="+approveKey, nil, nil)
	if rec.Code != http.StatusOK || info["userCode"] != userCode {
		t.Fatalf("info by token failed: %d %v", rec.Code, info)
	}
	compact := strings.ToLower(strings.ReplaceAll(userCode, "-", ""))
	rec, infoByCode := doDeviceReq(t, h, http.MethodGet, "/v1/auth/device/info?code="+compact, nil, nil)
	if rec.Code != http.StatusOK || infoByCode["requestId"] != reqID {
		t.Fatalf("info by code failed: %d %v", rec.Code, infoByCode)
	}

	// 4. Phone begins & finishes passkey assertion.
	rec, begin := doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/approve/begin", map[string]any{
		"approveKey": approveKey,
	}, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("approve begin failed: %d %s", rec.Code, rec.Body.String())
	}
	var credMap map[string]any
	if err := json.Unmarshal(va.Assert(begin["options"]), &credMap); err != nil {
		t.Fatal(err)
	}
	rec, _ = doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/approve/finish", map[string]any{
		"approveKey": approveKey,
		"credential": credMap,
	}, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("approve finish failed: %d %s", rec.Code, rec.Body.String())
	}

	// 5. Zen Browser polls once -> gets accessToken + remembered nx_rt refresh cookie; second poll is expired (single-use).
	rec, approved := doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/poll", map[string]any{
		"requestId": reqID,
		"pollKey":   pollKey,
	}, nil)
	if rec.Code != http.StatusOK || approved["status"] != "approved" {
		t.Fatalf("poll approved failed: %d %v", rec.Code, approved)
	}
	tok, _ := approved["accessToken"].(string)
	if tok == "" {
		t.Fatal("missing accessToken")
	}
	var foundRefresh bool
	for _, c := range rec.Result().Cookies() {
		if c.Name == refreshCookie && c.Value != "" && c.MaxAge > 29*24*3600 {
			foundRefresh = true
		}
	}
	if !foundRefresh {
		t.Fatal("expected 30-day nx_rt cookie on approved poll response")
	}

	// Single-use replay check:
	rec, replay := doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/poll", map[string]any{
		"requestId": reqID,
		"pollKey":   pollKey,
	}, nil)
	if rec.Code != http.StatusOK || replay["status"] != "expired" {
		t.Fatalf("expected expired on second poll, got %d %v", rec.Code, replay)
	}
}

func TestCrossDeviceStepUpAndExpiry(t *testing.T) {
	ctx := context.Background()
	svc, va := newDeviceTestService(t)
	h := svc.AccessGate(svc.DeviceAuthHandler())

	// Issue a real session for Zen Browser.
	rows, _ := svc.Passkeys.st.ListPasskeys(ctx)
	issued, err := svc.Sessions.Create(ctx, "Zen Browser", "203.0.113.9", "ID", rows[0].ID)
	if err != nil {
		t.Fatal(err)
	}
	authHdr := map[string]string{"Authorization": "Bearer " + issued.AccessToken}

	// Step-up without bearer fails 401.
	rec, _ := doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/start", map[string]any{"purpose": "stepup"}, nil)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401 without bearer, got %d", rec.Code)
	}

	rec, start := doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/start", map[string]any{"purpose": "stepup"}, authHdr)
	if rec.Code != http.StatusOK {
		t.Fatalf("stepup start failed: %d %s", rec.Code, rec.Body.String())
	}
	reqID := start["requestId"].(string)
	pollKey := start["pollKey"].(string)
	code := start["userCode"].(string)

	// Approve on phone using manual userCode.
	rec, begin := doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/approve/begin", map[string]any{"code": code}, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("stepup approve begin: %d", rec.Code)
	}
	var credMap map[string]any
	_ = json.Unmarshal(va.Assert(begin["options"]), &credMap)
	rec, _ = doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/approve/finish", map[string]any{
		"code":       code,
		"credential": credMap,
	}, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("stepup approve finish: %d", rec.Code)
	}

	// Poll from a DIFFERENT session must fail 401!
	otherIssued, _ := svc.Sessions.Create(ctx, "Other", "203.0.113.10", "ID", rows[0].ID)
	rec, _ = doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/poll", map[string]any{
		"requestId": reqID,
		"pollKey":   pollKey,
	}, map[string]string{"Authorization": "Bearer " + otherIssued.AccessToken})
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401 when polling step-up from wrong session, got %d", rec.Code)
	}

	// Start another step-up and redeem from matching session -> verifies as genuine passkey step-up token!
	_, start2 := doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/start", map[string]any{"purpose": "stepup"}, authHdr)
	_, begin2 := doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/approve/begin", map[string]any{"code": start2["userCode"]}, nil)
	_ = json.Unmarshal(va.Assert(begin2["options"]), &credMap)
	doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/approve/finish", map[string]any{"code": start2["userCode"], "credential": credMap}, nil)

	rec, stepOut := doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/poll", map[string]any{
		"requestId": start2["requestId"],
		"pollKey":   start2["pollKey"],
	}, authHdr)
	if rec.Code != http.StatusOK || stepOut["status"] != "approved" {
		t.Fatalf("stepup poll failed: %d %v", rec.Code, stepOut)
	}
	stepTok, _ := stepOut["stepUpToken"].(string)
	if err := svc.Tokens.VerifyStepUp(stepTok, issued.SessionID); err != nil {
		t.Fatalf("issued cross-device stepUpToken must pass passkey VerifyStepUp: %v", err)
	}

	// Expiry check:
	now := time.Now()
	svc.deviceNow = func() time.Time { return now }
	_, expStart := doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/start", map[string]any{"purpose": "login"}, nil)
	svc.deviceNow = func() time.Time { return now.Add(4 * time.Minute) }
	rec, expPoll := doDeviceReq(t, h, http.MethodPost, "/v1/auth/device/poll", map[string]any{
		"requestId": expStart["requestId"],
		"pollKey":   expStart["pollKey"],
	}, nil)
	if rec.Code != http.StatusOK || expPoll["status"] != "expired" {
		t.Fatalf("expected expired after TTL, got %d %v", rec.Code, expPoll)
	}
}
