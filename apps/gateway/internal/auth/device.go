package auth

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/json"
	"errors"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/middleware"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

const (
	deviceAuthTTL = 3 * time.Minute
	maxDeviceAuth = 32

	PurposeLogin  = "login"
	PurposeStepUp = "stepup"

	userCodeAlphabet = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
)

type deviceRequest struct {
	id                string
	purpose           string
	sessionID         string
	pollHash          [32]byte
	approveHash       [32]byte
	userCode          string // normalized 8 chars without dash
	deviceLabel       string
	deviceSummary     string
	ip                string
	country           string
	rememberDevice    bool
	ceremonyID        string
	approvedPasskeyID string
	rejected          bool
	expiresAt         time.Time
}

func (s *Service) nowDevice() time.Time {
	if s.deviceNow != nil {
		return s.deviceNow()
	}
	return time.Now()
}

func randomSecret(bytesLen int) (raw string, sum [32]byte, err error) {
	b := make([]byte, bytesLen)
	if _, err = rand.Read(b); err != nil {
		return "", [32]byte{}, err
	}
	raw = base64.RawURLEncoding.EncodeToString(b)
	return raw, sha256.Sum256([]byte(raw)), nil
}

func generateUserCode() (raw string, formatted string, err error) {
	b := make([]byte, 8)
	if _, err = rand.Read(b); err != nil {
		return "", "", err
	}
	out := make([]byte, 8)
	for i, v := range b {
		out[i] = userCodeAlphabet[int(v)%len(userCodeAlphabet)]
	}
	raw = string(out)
	return raw, raw[:4] + "-" + raw[4:], nil
}

func normalizeUserCode(in string) string {
	var b strings.Builder
	for _, r := range strings.ToUpper(strings.TrimSpace(in)) {
		if (r >= '2' && r <= '9') || (r >= 'A' && r <= 'Z' && r != 'I' && r != 'O') {
			b.WriteRune(r)
		}
	}
	return b.String()
}

func formatUserCode(raw string) string {
	if len(raw) == 8 {
		return raw[:4] + "-" + raw[4:]
	}
	return raw
}

func summarizeUserAgent(ua string) string {
	l := strings.ToLower(ua)
	browser := "Browser"
	switch {
	case strings.Contains(l, "zen/"):
		browser = "Zen Browser"
	case strings.Contains(l, "edg/"):
		browser = "Edge"
	case strings.Contains(l, "opr/") || strings.Contains(l, "opera"):
		browser = "Opera"
	case strings.Contains(l, "firefox/"):
		browser = "Firefox"
	case strings.Contains(l, "chrome/") || strings.Contains(l, "chromium/"):
		browser = "Chrome"
	case strings.Contains(l, "safari/"):
		browser = "Safari"
	}
	osName := ""
	switch {
	case strings.Contains(l, "android"):
		osName = "Android"
	case strings.Contains(l, "iphone") || strings.Contains(l, "ipad"):
		osName = "iOS"
	case strings.Contains(l, "mac os x") || strings.Contains(l, "macintosh"):
		osName = "macOS"
	case strings.Contains(l, "windows"):
		osName = "Windows"
	case strings.Contains(l, "linux"):
		osName = "Linux"
	}
	if osName != "" {
		return browser + " · " + osName
	}
	return browser
}

func (s *Service) pruneDeviceLocked(now time.Time) {
	if s.deviceReqs == nil {
		s.deviceReqs = make(map[string]*deviceRequest)
		return
	}
	for k, v := range s.deviceReqs {
		if now.After(v.expiresAt) {
			delete(s.deviceReqs, k)
		}
	}
}

func (s *Service) findByTokenOrCodeLocked(now time.Time, approveTok, code string) *deviceRequest {
	s.pruneDeviceLocked(now)
	if approveTok != "" {
		want := sha256.Sum256([]byte(strings.TrimSpace(approveTok)))
		for _, req := range s.deviceReqs {
			if subtle.ConstantTimeCompare(req.approveHash[:], want[:]) == 1 {
				return req
			}
		}
		return nil
	}
	norm := normalizeUserCode(code)
	if len(norm) != 8 {
		return nil
	}
	wantBytes := []byte(norm)
	for _, req := range s.deviceReqs {
		if subtle.ConstantTimeCompare([]byte(req.userCode), wantBytes) == 1 {
			return req
		}
	}
	return nil
}

func writeAuthJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	// #nosec G117 -- intentional ephemeral cross-device auth responses over Access-protected HTTPS
	_ = json.NewEncoder(w).Encode(payload)
}

func writeLockedProblem(w http.ResponseWriter, r *http.Request, until time.Time) {
	w.Header().Set("Retry-After", strconv.Itoa(int(time.Until(until).Seconds())+1))
	problem.Write(w, r, http.StatusTooManyRequests, problem.CodeLocked, "Too many failed attempts. Try again later.")
}

func (s *Service) actorEmail(ctx context.Context) string {
	if p, ok := PrincipalFrom(ctx); ok {
		return p.Email
	}
	return ""
}

func (s *Service) auditDevice(ctx context.Context, action, outcome, ip string, detail map[string]string) {
	if s.Audit == nil {
		return
	}
	s.Audit.Record(ctx, audit.Entry{
		Action:  action,
		Outcome: outcome,
		Actor:   s.actorEmail(ctx),
		IP:      ip,
		Detail:  detail,
	})
}

func (s *Service) failDeviceAttempt(ctx context.Context, action, key, ip string, cause error) {
	detail := map[string]string{"method": "cross_device"}
	if errors.Is(cause, ErrCloneWarning) {
		s.auditDevice(ctx, audit.ActionCloneWarning, audit.Denied, ip, nil)
		detail["reason"] = "clone_warning"
	}
	n, until, err := s.Lockout.Fail(ctx, key)
	if err != nil && s.Log != nil {
		s.Log.Error("lockout write failed", "err", err)
	}
	if !until.IsZero() && until.Unix() > 0 {
		s.auditDevice(ctx, audit.ActionLockout, audit.Denied, ip, map[string]string{"failures": strconv.Itoa(n)})
	}
	s.auditDevice(ctx, action, audit.Failure, ip, detail)
}

// DeviceAuthHandler serves cross-device passkey login and step-up endpoints under /v1/auth/device/*.
// All routes are gated by Cloudflare Access (AccessGate) at the router level.
func (s *Service) DeviceAuthHandler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/auth/device/start", s.handleDeviceStart)
	mux.HandleFunc("GET /v1/auth/device/info", s.handleDeviceInfo)
	mux.HandleFunc("POST /v1/auth/device/approve/begin", s.handleDeviceApproveBegin)
	mux.HandleFunc("POST /v1/auth/device/approve/finish", s.handleDeviceApproveFinish)
	mux.HandleFunc("POST /v1/auth/device/reject", s.handleDeviceReject)
	mux.HandleFunc("POST /v1/auth/device/poll", s.handleDevicePoll)
	mux.HandleFunc("/v1/auth/device/", problem.NotFound)
	return mux
}

func (s *Service) handleDeviceStart(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	ip := middleware.ClientIP(r)
	country := r.Header.Get("CF-IPCountry")

	var body struct {
		Purpose        string `json:"purpose"`
		RememberDevice bool   `json:"rememberDevice"`
	}
	if r.ContentLength > 0 {
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			problem.BadRequest(w, r)
			return
		}
	}
	purpose := body.Purpose
	if purpose == "" {
		purpose = PurposeLogin
	}
	if purpose != PurposeLogin && purpose != PurposeStepUp {
		problem.BadRequest(w, r)
		return
	}

	var sessionID string
	lockKey := "login:" + ip
	if purpose == PurposeStepUp {
		tok := bearer(r)
		if tok == "" {
			problem.Unauthenticated(w, r)
			return
		}
		sess, err := s.Sessions.Authenticate(ctx, tok)
		if err != nil {
			problem.Unauthenticated(w, r)
			return
		}
		sessionID = sess.ID
		lockKey = "stepup:" + sessionID
	}

	if locked, until, err := s.Lockout.Check(ctx, lockKey); err != nil {
		problem.Internal(w, r)
		return
	} else if locked {
		writeLockedProblem(w, r, until)
		return
	}

	n, err := s.Passkeys.Count(ctx)
	if err != nil {
		problem.Internal(w, r)
		return
	}
	if n == 0 {
		problem.Write(w, r, http.StatusConflict, "no_passkey", "No passkey registered yet")
		return
	}

	pollKey, pollHash, err := randomSecret(32)
	if err != nil {
		problem.Internal(w, r)
		return
	}
	approveKey, approveHash, err := randomSecret(24)
	if err != nil {
		problem.Internal(w, r)
		return
	}
	rawCode, displayCode, err := generateUserCode()
	if err != nil {
		problem.Internal(w, r)
		return
	}

	now := s.nowDevice()
	exp := now.Add(deviceAuthTTL)
	reqID := uuid.NewString()
	summary := summarizeUserAgent(r.UserAgent())

	s.deviceMu.Lock()
	s.pruneDeviceLocked(now)
	if len(s.deviceReqs) >= maxDeviceAuth {
		s.deviceMu.Unlock()
		problem.Write(w, r, http.StatusTooManyRequests, problem.CodeRateLimited, "Too many pending sign-in requests")
		return
	}
	// Ensure userCode uniqueness among active pending requests.
	for _, existing := range s.deviceReqs {
		if existing.userCode == rawCode {
			s.deviceMu.Unlock()
			problem.Internal(w, r)
			return
		}
	}
	s.deviceReqs[reqID] = &deviceRequest{
		id:             reqID,
		purpose:        purpose,
		sessionID:      sessionID,
		pollHash:       pollHash,
		approveHash:    approveHash,
		userCode:       rawCode,
		deviceLabel:    deviceLabel("", r),
		deviceSummary:  summary,
		ip:             ip,
		country:        country,
		rememberDevice: body.RememberDevice,
		expiresAt:      exp,
	}
	s.deviceMu.Unlock()

	writeAuthJSON(w, http.StatusOK, map[string]any{
		"requestId":     reqID,
		"pollKey":       pollKey,
		"approveKey":    approveKey,
		"userCode":      displayCode,
		"deviceSummary": summary,
		"purpose":       purpose,
		"expiresAt":     exp.UTC().Format(time.RFC3339),
	})
}

func (s *Service) handleDeviceInfo(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	ip := middleware.ClientIP(r)
	lockKey := "device_lookup:" + ip
	if locked, until, err := s.Lockout.Check(ctx, lockKey); err != nil {
		problem.Internal(w, r)
		return
	} else if locked {
		writeLockedProblem(w, r, until)
		return
	}

	approveKey := r.URL.Query().Get("t")
	code := r.URL.Query().Get("code")
	if approveKey == "" && code == "" {
		problem.BadRequest(w, r)
		return
	}

	now := s.nowDevice()
	s.deviceMu.Lock()
	req := s.findByTokenOrCodeLocked(now, approveKey, code)
	if req == nil || req.rejected {
		s.deviceMu.Unlock()
		_, _, _ = s.Lockout.Fail(ctx, lockKey)
		problem.Write(w, r, http.StatusNotFound, "device_request_not_found", "Request expired or invalid")
		return
	}
	out := map[string]any{
		"requestId":     req.id,
		"purpose":       req.purpose,
		"userCode":      formatUserCode(req.userCode),
		"deviceSummary": req.deviceSummary,
		"country":       req.country,
		"approved":      req.approvedPasskeyID != "",
		"expiresAt":     req.expiresAt.UTC().Format(time.RFC3339),
	}
	s.deviceMu.Unlock()

	writeAuthJSON(w, http.StatusOK, out)
}

func (s *Service) handleDeviceApproveBegin(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	ip := middleware.ClientIP(r)

	var body struct {
		ApproveKey string `json:"approveKey"`
		Code       string `json:"code"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil || (body.ApproveKey == "" && body.Code == "") {
		problem.BadRequest(w, r)
		return
	}

	lookupKey := "device_lookup:" + ip
	if locked, until, err := s.Lockout.Check(ctx, lookupKey); err != nil {
		problem.Internal(w, r)
		return
	} else if locked {
		writeLockedProblem(w, r, until)
		return
	}

	now := s.nowDevice()
	s.deviceMu.Lock()
	req := s.findByTokenOrCodeLocked(now, body.ApproveKey, body.Code)
	if req == nil || req.rejected || req.approvedPasskeyID != "" {
		s.deviceMu.Unlock()
		if req == nil {
			_, _, _ = s.Lockout.Fail(ctx, lookupKey)
		}
		problem.Write(w, r, http.StatusNotFound, "device_request_not_found", "Request expired or already used")
		return
	}
	reqID := req.id
	purpose := req.purpose
	sessID := req.sessionID
	s.deviceMu.Unlock()

	lockKey := "login:" + ip
	kind := KindLogin
	if purpose == PurposeStepUp {
		lockKey = "stepup:" + sessID
		kind = KindStepUp
	}
	if locked, until, err := s.Lockout.Check(ctx, lockKey); err != nil {
		problem.Internal(w, r)
		return
	} else if locked {
		writeLockedProblem(w, r, until)
		return
	}

	opts, cid, err := s.Passkeys.BeginAssertion(ctx, kind)
	if err != nil {
		problem.Internal(w, r)
		return
	}
	outOpts, err := toOptions(opts)
	if err != nil {
		problem.Internal(w, r)
		return
	}

	s.deviceMu.Lock()
	cur, ok := s.deviceReqs[reqID]
	if !ok || s.nowDevice().After(cur.expiresAt) || cur.rejected || cur.approvedPasskeyID != "" {
		s.deviceMu.Unlock()
		problem.Write(w, r, http.StatusNotFound, "device_request_not_found", "Request expired or already used")
		return
	}
	cur.ceremonyID = cid
	s.deviceMu.Unlock()

	writeAuthJSON(w, http.StatusOK, map[string]any{
		"requestId": reqID,
		"options":   outOpts,
	})
}

func (s *Service) handleDeviceApproveFinish(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	ip := middleware.ClientIP(r)

	var body struct {
		ApproveKey string         `json:"approveKey"`
		Code       string         `json:"code"`
		Credential map[string]any `json:"credential"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil || len(body.Credential) == 0 || (body.ApproveKey == "" && body.Code == "") {
		problem.BadRequest(w, r)
		return
	}

	now := s.nowDevice()
	s.deviceMu.Lock()
	req := s.findByTokenOrCodeLocked(now, body.ApproveKey, body.Code)
	if req == nil || req.rejected || req.approvedPasskeyID != "" || req.ceremonyID == "" {
		s.deviceMu.Unlock()
		problem.Write(w, r, http.StatusNotFound, "device_request_not_found", "Request expired or invalid")
		return
	}
	reqID := req.id
	purpose := req.purpose
	sessID := req.sessionID
	cid := req.ceremonyID
	req.ceremonyID = "" // single-use ceremony
	s.deviceMu.Unlock()

	lockKey := "login:" + ip
	kind := KindLogin
	auditAction := audit.ActionLogin
	if purpose == PurposeStepUp {
		lockKey = "stepup:" + sessID
		kind = KindStepUp
		auditAction = audit.ActionStepUp
	}
	if locked, until, err := s.Lockout.Check(ctx, lockKey); err != nil {
		problem.Internal(w, r)
		return
	} else if locked {
		writeLockedProblem(w, r, until)
		return
	}

	raw, err := json.Marshal(body.Credential)
	if err != nil {
		problem.BadRequest(w, r)
		return
	}
	pk, err := s.Passkeys.FinishAssertion(ctx, kind, cid, raw)
	if err != nil {
		if errors.Is(err, ErrCeremony) {
			problem.BadRequest(w, r)
			return
		}
		if errors.Is(err, ErrPasskey) || errors.Is(err, ErrCloneWarning) {
			s.failDeviceAttempt(ctx, auditAction, lockKey, ip, err)
			problem.Write(w, r, http.StatusUnauthorized, problem.CodeUnauthenticated, "Passkey verification failed")
			return
		}
		problem.Internal(w, r)
		return
	}
	_ = s.Lockout.Success(ctx, lockKey)
	_ = s.Lockout.Success(ctx, "device_lookup:"+ip)

	s.deviceMu.Lock()
	cur, ok := s.deviceReqs[reqID]
	if !ok || s.nowDevice().After(cur.expiresAt) || cur.rejected {
		s.deviceMu.Unlock()
		problem.Write(w, r, http.StatusNotFound, "device_request_not_found", "Request expired")
		return
	}
	cur.approvedPasskeyID = pk
	s.deviceMu.Unlock()

	writeAuthJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Service) handleDeviceReject(w http.ResponseWriter, r *http.Request) {
	var body struct {
		RequestID  string `json:"requestId"`
		PollKey    string `json:"pollKey"`
		ApproveKey string `json:"approveKey"`
		Code       string `json:"code"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		problem.BadRequest(w, r)
		return
	}

	now := s.nowDevice()
	s.deviceMu.Lock()
	defer s.deviceMu.Unlock()
	s.pruneDeviceLocked(now)

	if body.RequestID != "" && body.PollKey != "" {
		if req, ok := s.deviceReqs[body.RequestID]; ok {
			want := sha256.Sum256([]byte(body.PollKey))
			if subtle.ConstantTimeCompare(req.pollHash[:], want[:]) == 1 {
				delete(s.deviceReqs, body.RequestID)
			}
		}
		writeAuthJSON(w, http.StatusOK, map[string]any{"ok": true})
		return
	}

	if req := s.findByTokenOrCodeLocked(now, body.ApproveKey, body.Code); req != nil {
		req.rejected = true
	}
	writeAuthJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Service) handleDevicePoll(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	ip := middleware.ClientIP(r)

	var body struct {
		RequestID string `json:"requestId"`
		PollKey   string `json:"pollKey"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.RequestID == "" || body.PollKey == "" {
		problem.BadRequest(w, r)
		return
	}

	now := s.nowDevice()
	s.deviceMu.Lock()
	s.pruneDeviceLocked(now)
	req, ok := s.deviceReqs[body.RequestID]
	if !ok {
		s.deviceMu.Unlock()
		writeAuthJSON(w, http.StatusOK, map[string]any{"status": "expired"})
		return
	}
	want := sha256.Sum256([]byte(body.PollKey))
	if subtle.ConstantTimeCompare(req.pollHash[:], want[:]) != 1 {
		s.deviceMu.Unlock()
		problem.Unauthenticated(w, r)
		return
	}
	if req.rejected {
		delete(s.deviceReqs, body.RequestID)
		s.deviceMu.Unlock()
		writeAuthJSON(w, http.StatusOK, map[string]any{"status": "rejected"})
		return
	}
	if req.approvedPasskeyID == "" {
		exp := req.expiresAt
		s.deviceMu.Unlock()
		writeAuthJSON(w, http.StatusOK, map[string]any{
			"status":    "pending",
			"expiresAt": exp.UTC().Format(time.RFC3339),
		})
		return
	}
	// Approved: consume single-use entry atomically before issuing tokens.
	consumed := *req
	delete(s.deviceReqs, body.RequestID)
	s.deviceMu.Unlock()

	if consumed.purpose == PurposeStepUp {
		tok := bearer(r)
		if tok == "" {
			problem.Unauthenticated(w, r)
			return
		}
		sess, err := s.Sessions.Authenticate(ctx, tok)
		if err != nil || sess.ID != consumed.sessionID {
			problem.Unauthenticated(w, r)
			return
		}
		stepTok, stepExp, err := s.Tokens.IssueStepUp(consumed.sessionID)
		if err != nil {
			problem.Internal(w, r)
			return
		}
		s.auditDevice(ctx, audit.ActionStepUp, audit.Success, ip, map[string]string{
			"passkey": consumed.approvedPasskeyID,
			"method":  "cross_device",
		})
		writeAuthJSON(w, http.StatusOK, map[string]any{
			"status":      "approved",
			"stepUpToken": stepTok,
			"expiresAt":   stepExp.UTC().Format(time.RFC3339),
		})
		return
	}

	is, err := s.Sessions.create(ctx, consumed.deviceLabel, consumed.ip, consumed.country, consumed.approvedPasskeyID, consumed.rememberDevice)
	if err != nil {
		problem.Internal(w, r)
		return
	}
	s.setCookie(w, refreshCookie, is.RefreshToken, int(is.RefreshExpiry.Sub(s.Sessions.now()).Seconds()))
	s.auditDevice(ctx, audit.ActionLogin, audit.Success, consumed.ip, map[string]string{
		"passkey": consumed.approvedPasskeyID,
		"country": consumed.country,
		"method":  "cross_device",
	})
	writeAuthJSON(w, http.StatusOK, map[string]any{
		"status":      "approved",
		"accessToken": is.AccessToken,
		"expiresAt":   is.AccessExpiry.UTC().Format(time.RFC3339),
	})
}
