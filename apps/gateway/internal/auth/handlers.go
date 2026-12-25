package auth

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strconv"
	"time"

	"github.com/google/uuid"
	openapi_types "github.com/oapi-codegen/runtime/types"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/middleware"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

// Handlers implements the auth operations of the generated strict server.
type Handlers struct{ *Service }

func clientInfo(ctx context.Context) (ip, country string, r *http.Request, w http.ResponseWriter) {
	r, w = httpctx.Request(ctx), httpctx.Writer(ctx)
	if r == nil || w == nil {
		return "", "", nil, nil
	}
	return middleware.ClientIP(r), r.Header.Get("CF-IPCountry"), r, w
}

func (h *Handlers) actor(ctx context.Context) string {
	if p, ok := PrincipalFrom(ctx); ok {
		return p.Email
	}
	return ""
}

func (h *Handlers) record(ctx context.Context, action, outcome, ip string, detail map[string]string) {
	h.Audit.Record(ctx, audit.Entry{Action: action, Outcome: outcome, Actor: h.actor(ctx), IP: ip, Detail: detail})
}

func toOptions(v any) (api.WebAuthnOptions, error) {
	raw, err := json.Marshal(v)
	if err != nil {
		return nil, err
	}
	var m api.WebAuthnOptions
	return m, json.Unmarshal(raw, &m)
}

func ceremonyID(r *http.Request) (string, error) {
	c, err := r.Cookie(ceremonyCookie)
	if err != nil || c.Value == "" {
		return "", problem.ErrBadRequest
	}
	return c.Value, nil
}

func lockedErr(until time.Time, w http.ResponseWriter) error {
	w.Header().Set("Retry-After", strconv.Itoa(int(time.Until(until).Seconds())+1))
	return problem.Err(http.StatusTooManyRequests, problem.CodeLocked, "Too many failed attempts. Try again later.")
}

// GetAuthStatus reports onboarding/session state. Only Cloudflare Access is required.
func (h *Handlers) GetAuthStatus(ctx context.Context, _ api.GetAuthStatusRequestObject) (api.GetAuthStatusResponseObject, error) {
	p, _ := PrincipalFrom(ctx)
	n, err := h.Passkeys.Count(ctx)
	if err != nil {
		return nil, err
	}
	vault := h.Vault != nil && h.Vault.Initialized(ctx)
	google := h.Google != nil && h.Google.Linked(ctx)
	escrowOK := h.Escrow != nil && h.Escrow.Registered(ctx)
	recovery := n == 0 && vault
	locale := api.AuthStatusLocale("en")
	if r := httpctx.Request(ctx); r != nil {
		if c, err := r.Cookie("NYX_LOCALE"); err == nil && c.Value == "id" {
			locale = "id"
		}
	}
	return api.GetAuthStatus200JSONResponse{
		AccessEmail: openapi_types.Email(p.Email), HasPasskey: n > 0, Authenticated: p.Session != nil,
		VaultInitialized: vault, GoogleLinked: &google, EscrowRegistered: escrowOK, RecoveryMode: &recovery, Locale: locale,
	}, nil
}

// registrationAllowed enforces: the very first passkey needs only Access; later ones need session + step-up.
func (h *Handlers) registrationAllowed(ctx context.Context, r *http.Request, count int) error {
	if count == 0 {
		return nil
	}
	return h.RequireStepUp(ctx, r)
}

func (h *Handlers) BeginPasskeyRegistration(ctx context.Context, req api.BeginPasskeyRegistrationRequestObject) (api.BeginPasskeyRegistrationResponseObject, error) {
	ip, _, r, w := clientInfo(ctx)
	n, err := h.Passkeys.Count(ctx)
	if err != nil {
		return nil, err
	}
	if err := h.registrationAllowed(ctx, r, n); err != nil {
		h.record(ctx, audit.ActionPasskeyRegistered, audit.Denied, ip, map[string]string{"stage": "begin"})
		return nil, err
	}
	opts, cid, err := h.Passkeys.BeginRegistration(ctx, req.Body.DeviceLabel)
	if err != nil {
		return nil, err
	}
	out, err := toOptions(opts)
	if err != nil {
		return nil, err
	}
	h.setCookie(w, ceremonyCookie, cid, int(ceremonyTTL.Seconds()))
	return api.BeginPasskeyRegistration200JSONResponse(out), nil
}

func (h *Handlers) FinishPasskeyRegistration(ctx context.Context, req api.FinishPasskeyRegistrationRequestObject) (api.FinishPasskeyRegistrationResponseObject, error) {
	ip, country, r, w := clientInfo(ctx)
	cid, err := ceremonyID(r)
	if err != nil {
		return nil, err
	}
	raw, err := json.Marshal(req.Body.Credential)
	if err != nil {
		return nil, problem.ErrBadRequest
	}
	label := ""
	if req.Body.DeviceLabel != nil {
		label = *req.Body.DeviceLabel
	}

	h.regMu.Lock() // the "first passkey" decision and the insert must be atomic
	n, err := h.Passkeys.Count(ctx)
	if err == nil {
		err = h.registrationAllowed(ctx, r, n)
	}
	var id string
	if err == nil {
		id, label, err = h.Passkeys.FinishRegistration(ctx, cid, raw, label)
	}
	h.regMu.Unlock()
	h.setCookie(w, ceremonyCookie, "", -1)

	if err != nil {
		h.record(ctx, audit.ActionPasskeyRegistered, audit.Failure, ip, nil)
		if errors.Is(err, ErrCeremony) || errors.Is(err, ErrPasskey) {
			return nil, problem.ErrBadRequest
		}
		return nil, err
	}
	h.record(ctx, audit.ActionPasskeyRegistered, audit.Success, ip, map[string]string{"passkey": id})

	if p, ok := PrincipalFrom(ctx); ok && p.Session != nil { // adding a device while signed in
		at, exp, err := h.Tokens.IssueAccess(p.Session.ID)
		if err != nil {
			return nil, err
		}
		return api.FinishPasskeyRegistration200JSONResponse{AccessToken: at, ExpiresAt: exp}, nil
	}
	// First passkey: registration doubles as the first login.
	is, err := h.Sessions.Create(ctx, deviceLabel(label, r), ip, country, id)
	if err != nil {
		return nil, err
	}
	h.setCookie(w, refreshCookie, is.RefreshToken, int(RefreshTTL.Seconds()))
	return api.FinishPasskeyRegistration200JSONResponse{AccessToken: is.AccessToken, ExpiresAt: is.AccessExpiry}, nil
}

func deviceLabel(label string, r *http.Request) string {
	if label != "" {
		return label
	}
	if ua := r.UserAgent(); ua != "" {
		if len(ua) > 80 {
			ua = ua[:80]
		}
		return ua
	}
	return "Unknown device"
}

func (h *Handlers) BeginPasskeyLogin(ctx context.Context, _ api.BeginPasskeyLoginRequestObject) (api.BeginPasskeyLoginResponseObject, error) {
	ip, _, _, w := clientInfo(ctx)
	if locked, until, err := h.Lockout.Check(ctx, "login:"+ip); err != nil {
		return nil, err
	} else if locked {
		return nil, lockedErr(until, w)
	}
	if n, err := h.Passkeys.Count(ctx); err != nil {
		return nil, err
	} else if n == 0 {
		return nil, problem.Err(http.StatusConflict, "no_passkey", "No passkey registered yet")
	}
	opts, cid, err := h.Passkeys.BeginAssertion(ctx, KindLogin)
	if err != nil {
		return nil, err
	}
	out, err := toOptions(opts)
	if err != nil {
		return nil, err
	}
	h.setCookie(w, ceremonyCookie, cid, int(ceremonyTTL.Seconds()))
	return api.BeginPasskeyLogin200JSONResponse(out), nil
}

// failAttempt records a failed login/step-up attempt and applies the exponential lock.
func (h *Handlers) failAttempt(ctx context.Context, action, key, ip string, cause error) {
	outcome := audit.Failure
	detail := map[string]string{}
	if errors.Is(cause, ErrCloneWarning) {
		h.record(ctx, audit.ActionCloneWarning, audit.Denied, ip, nil)
		detail["reason"] = "clone_warning"
	}
	n, until, err := h.Lockout.Fail(ctx, key)
	if err != nil {
		h.Log.Error("lockout write failed", "err", err)
	}
	if !until.IsZero() && until.Unix() > 0 {
		h.record(ctx, audit.ActionLockout, audit.Denied, ip, map[string]string{"failures": strconv.Itoa(n)})
	}
	h.record(ctx, action, outcome, ip, detail)
}

func (h *Handlers) FinishPasskeyLogin(ctx context.Context, req api.FinishPasskeyLoginRequestObject) (api.FinishPasskeyLoginResponseObject, error) {
	ip, country, r, w := clientInfo(ctx)
	key := "login:" + ip
	if locked, until, err := h.Lockout.Check(ctx, key); err != nil {
		return nil, err
	} else if locked {
		return nil, lockedErr(until, w)
	}
	cid, err := ceremonyID(r)
	if err != nil {
		return nil, err
	}
	raw, err := json.Marshal(req.Body.Credential)
	if err != nil {
		return nil, problem.ErrBadRequest
	}
	pk, err := h.Passkeys.FinishAssertion(ctx, KindLogin, cid, raw)
	h.setCookie(w, ceremonyCookie, "", -1)
	if err != nil {
		if errors.Is(err, ErrCeremony) {
			return nil, problem.ErrBadRequest
		}
		if errors.Is(err, ErrPasskey) || errors.Is(err, ErrCloneWarning) {
			h.failAttempt(ctx, audit.ActionLogin, key, ip, err)
			return nil, problem.Err(http.StatusUnauthorized, problem.CodeUnauthenticated, "Passkey verification failed")
		}
		return nil, err
	}
	_ = h.Lockout.Success(ctx, key)
	is, err := h.Sessions.create(ctx, deviceLabel("", r), ip, country, pk, req.Body.RememberDevice != nil && *req.Body.RememberDevice)
	if err != nil {
		return nil, err
	}
	h.setCookie(w, refreshCookie, is.RefreshToken, int(is.RefreshExpiry.Sub(h.Sessions.now()).Seconds()))
	h.record(ctx, audit.ActionLogin, audit.Success, ip, map[string]string{"passkey": pk, "country": country})
	return api.FinishPasskeyLogin200JSONResponse{AccessToken: is.AccessToken, ExpiresAt: is.AccessExpiry}, nil
}

func (h *Handlers) RefreshSession(ctx context.Context, _ api.RefreshSessionRequestObject) (api.RefreshSessionResponseObject, error) {
	ip, _, r, w := clientInfo(ctx)
	c, err := r.Cookie(refreshCookie)
	if err != nil {
		return nil, problem.ErrUnauthenticated
	}
	is, err := h.Sessions.Refresh(ctx, c.Value, ip)
	switch {
	case err == nil:
		h.setCookie(w, refreshCookie, is.RefreshToken, int(is.RefreshExpiry.Sub(h.Sessions.now()).Seconds()))
		return api.RefreshSession200JSONResponse{AccessToken: is.AccessToken, ExpiresAt: is.AccessExpiry}, nil
	case errors.Is(err, ErrRefreshRace):
		return nil, problem.Err(http.StatusConflict, "refresh_race", "Refresh already in progress")
	case errors.Is(err, ErrReuseDetected):
		h.setCookie(w, refreshCookie, "", -1)
		h.record(ctx, audit.ActionReuseDetected, audit.Denied, ip, nil)
		return nil, problem.Err(http.StatusUnauthorized, "session_revoked", "Session revoked")
	case errors.Is(err, ErrInvalidRefresh):
		h.setCookie(w, refreshCookie, "", -1)
		return nil, problem.ErrUnauthenticated
	default:
		return nil, err
	}
}

func (h *Handlers) Logout(ctx context.Context, _ api.LogoutRequestObject) (api.LogoutResponseObject, error) {
	ip, _, _, w := clientInfo(ctx)
	p, err := requireSession(ctx)
	if err != nil {
		return nil, err
	}
	if _, err := h.Sessions.Revoke(ctx, p.Session.ID); err != nil {
		return nil, err
	}
	h.setCookie(w, refreshCookie, "", -1)
	h.record(ctx, audit.ActionLogout, audit.Success, ip, nil)
	return api.Logout204Response{}, nil
}

func (h *Handlers) ListSessions(ctx context.Context, _ api.ListSessionsRequestObject) (api.ListSessionsResponseObject, error) {
	p, err := requireSession(ctx)
	if err != nil {
		return nil, err
	}
	rows, err := h.Sessions.List(ctx)
	if err != nil {
		return nil, err
	}
	items := make([]api.Session, 0, len(rows))
	for _, s := range rows {
		id, _ := uuid.Parse(s.ID)
		ip, country := s.Ip, s.Country
		items = append(items, api.Session{
			Id: id, DeviceLabel: s.DeviceLabel, Ip: &ip, Country: &country,
			CreatedAt: time.Unix(s.CreatedAt, 0).UTC(), LastSeenAt: time.Unix(s.LastSeenAt, 0).UTC(), Current: s.ID == p.Session.ID,
		})
	}
	return api.ListSessions200JSONResponse{Items: items}, nil
}

func (h *Handlers) RevokeAllSessions(ctx context.Context, _ api.RevokeAllSessionsRequestObject) (api.RevokeAllSessionsResponseObject, error) {
	ip, _, _, _ := clientInfo(ctx)
	p, err := requireSession(ctx)
	if err != nil {
		return nil, err
	}
	if err := h.Sessions.RevokeAllExcept(ctx, p.Session.ID); err != nil {
		return nil, err
	}
	h.record(ctx, audit.ActionSessionRevoked, audit.Success, ip, map[string]string{"scope": "all-others"})
	return api.RevokeAllSessions204Response{}, nil
}

func (h *Handlers) RevokeSession(ctx context.Context, req api.RevokeSessionRequestObject) (api.RevokeSessionResponseObject, error) {
	ip, _, _, _ := clientInfo(ctx)
	if _, err := requireSession(ctx); err != nil {
		return nil, err
	}
	ok, err := h.Sessions.Revoke(ctx, req.Id.String())
	if err != nil {
		return nil, err
	}
	if !ok {
		return nil, problem.ErrNotFound
	}
	h.record(ctx, audit.ActionSessionRevoked, audit.Success, ip, map[string]string{"session": req.Id.String()})
	return api.RevokeSession204Response{}, nil
}

func (h *Handlers) ListPasskeys(ctx context.Context, _ api.ListPasskeysRequestObject) (api.ListPasskeysResponseObject, error) {
	if _, err := requireSession(ctx); err != nil {
		return nil, err
	}
	rows, err := h.Passkeys.st.ListPasskeys(ctx)
	if err != nil {
		return nil, err
	}
	items := make([]api.Passkey, 0, len(rows))
	for _, p := range rows {
		id, _ := uuid.Parse(p.ID)
		it := api.Passkey{Id: id, Label: p.Label, CreatedAt: time.Unix(p.CreatedAt, 0).UTC(), Prf: p.Prf == 1}
		if p.LastUsedAt.Valid {
			t := time.Unix(p.LastUsedAt.Int64, 0).UTC()
			it.LastUsedAt = &t
		}
		items = append(items, it)
	}
	return api.ListPasskeys200JSONResponse{Items: items}, nil
}

func (h *Handlers) DeletePasskey(ctx context.Context, req api.DeletePasskeyRequestObject) (api.DeletePasskeyResponseObject, error) {
	ip, _, _, _ := clientInfo(ctx)
	ok, err := h.Passkeys.Delete(ctx, req.Id.String())
	if errors.Is(err, ErrLastPasskey) {
		return nil, problem.Err(http.StatusConflict, "last_passkey", "The last passkey cannot be removed")
	}
	if err != nil {
		return nil, err
	}
	if !ok {
		return nil, problem.ErrNotFound
	}
	h.record(ctx, audit.ActionPasskeyDeleted, audit.Success, ip, map[string]string{"passkey": req.Id.String()})
	return api.DeletePasskey204Response{}, nil
}

func (h *Handlers) BeginStepUp(ctx context.Context, req api.BeginStepUpRequestObject) (api.BeginStepUpResponseObject, error) {
	ip, _, r, w := clientInfo(ctx)
	p, err := requireSession(ctx)
	if err != nil {
		return nil, err
	}
	if req.Params.AllowTrusted != nil && *req.Params.AllowTrusted {
		cookie, err := r.Cookie(refreshCookie)
		if err != nil {
			return nil, problem.ErrUnauthenticated
		}
		until := h.Sessions.BrowserSessionUntil(p.Session, cookie.Value)
		if until.IsZero() {
			return nil, problem.ErrUnauthenticated
		}
		tok, exp, err := h.Tokens.IssueOperationStepUp(p.Session.ID, until)
		if err != nil {
			return nil, err
		}
		h.record(ctx, audit.ActionStepUp, audit.Success, ip, map[string]string{"method": "browser_session"})
		return api.BeginStepUp201JSONResponse{Token: tok, ExpiresAt: exp}, nil
	}
	opts, cid, err := h.Passkeys.BeginAssertion(ctx, KindStepUp)
	if err != nil {
		return nil, err
	}
	out, err := toOptions(opts)
	if err != nil {
		return nil, err
	}
	h.setCookie(w, ceremonyCookie, cid, int(ceremonyTTL.Seconds()))
	return api.BeginStepUp200JSONResponse(out), nil
}

func (h *Handlers) FinishStepUp(ctx context.Context, req api.FinishStepUpRequestObject) (api.FinishStepUpResponseObject, error) {
	ip, _, r, w := clientInfo(ctx)
	p, err := requireSession(ctx)
	if err != nil {
		return nil, err
	}
	key := "stepup:" + p.Session.ID
	if locked, until, err := h.Lockout.Check(ctx, key); err != nil {
		return nil, err
	} else if locked {
		return nil, lockedErr(until, w)
	}
	cid, err := ceremonyID(r)
	if err != nil {
		return nil, err
	}
	raw, err := json.Marshal(req.Body.Credential)
	if err != nil {
		return nil, problem.ErrBadRequest
	}
	_, err = h.Passkeys.FinishAssertion(ctx, KindStepUp, cid, raw)
	h.setCookie(w, ceremonyCookie, "", -1)
	if err != nil {
		if errors.Is(err, ErrCeremony) {
			return nil, problem.ErrBadRequest
		}
		if errors.Is(err, ErrPasskey) || errors.Is(err, ErrCloneWarning) {
			h.failAttempt(ctx, audit.ActionStepUp, key, ip, err)
			return nil, problem.Err(http.StatusUnauthorized, problem.CodeUnauthenticated, "Passkey verification failed")
		}
		return nil, err
	}
	_ = h.Lockout.Success(ctx, key)
	tok, exp, err := h.Tokens.IssueStepUp(p.Session.ID)
	if err != nil {
		return nil, err
	}
	h.record(ctx, audit.ActionStepUp, audit.Success, ip, nil)
	return api.FinishStepUp200JSONResponse{Token: tok, ExpiresAt: exp}, nil
}
