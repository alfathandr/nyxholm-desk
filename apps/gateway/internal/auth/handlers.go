package auth

import (
	"context"
	"database/sql"
	"errors"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/middleware"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

// Handlers implements the auth and user operations of the generated strict server.
type Handlers struct{ *Service }

func clientInfo(ctx context.Context) (ip, country string, r *http.Request, w http.ResponseWriter) {
	r, w = httpctx.Request(ctx), httpctx.Writer(ctx)
	if r == nil || w == nil {
		return "", "", nil, nil
	}
	return middleware.ClientIP(r), r.Header.Get("CF-IPCountry"), r, w
}

// record writes an audit entry for the signed-in caller.
func (h *Handlers) record(ctx context.Context, action, outcome string, detail map[string]string) {
	p, _ := PrincipalFrom(ctx)
	h.recordAs(ctx, p.Email, action, outcome, detail)
}

func (h *Handlers) recordAs(ctx context.Context, actor, action, outcome string, detail map[string]string) {
	ip, _, _, _ := clientInfo(ctx)
	h.Audit.Record(ctx, audit.Entry{Action: action, Outcome: outcome, Actor: actor, IP: ip, Detail: detail})
}

// userError turns an error of Users into the response for it.
func (h *Handlers) userError(ctx context.Context, err error) error {
	var locked *LockedError
	switch {
	case errors.As(err, &locked):
		_, _, _, w := clientInfo(ctx)
		w.Header().Set("Retry-After", strconv.Itoa(max(1, int(locked.Until.Sub(h.Sessions.now()).Seconds())+1)))
		return problem.Err(http.StatusTooManyRequests, problem.CodeLocked, "Terlalu banyak percobaan. Coba lagi nanti.")
	case errors.Is(err, ErrBadLogin):
		return problem.Err(http.StatusUnauthorized, "invalid_credentials", "Email atau password salah.")
	case errors.Is(err, ErrCode):
		return problem.Err(http.StatusUnprocessableEntity, "wrong_code", "Kode salah atau sudah tidak berlaku. Minta kode baru.")
	case errors.Is(err, tradingx.ErrInvalidNotificationConfig):
		return problem.Err(http.StatusUnprocessableEntity, "invalid_phone", "Nomor WhatsApp tidak valid. Contoh: 081234567890.")
	case errors.Is(err, ErrPasswordLength):
		return problem.Err(http.StatusUnprocessableEntity, "password_length", "Password harus 12 sampai 128 karakter.")
	case errors.Is(err, ErrEmail):
		return problem.Err(http.StatusUnprocessableEntity, "invalid_email", "Alamat email tidak valid.")
	case errors.Is(err, ErrEmailTaken):
		return problem.Err(http.StatusConflict, "email_taken", "Email ini sudah dipakai pengguna lain.")
	case errors.Is(err, ErrAdminUser):
		return problem.Err(http.StatusForbidden, "admin_managed_on_server", "Akun admin hanya diubah lewat perintah di server.")
	case errors.Is(err, ErrNoUser):
		return problem.ErrNotFound
	}
	return err
}

// me describes the signed-in user to the browser.
func (h *Handlers) me(ctx context.Context, user *db.User) (api.Me, error) {
	bots, err := h.Users.BotsOf(ctx, user)
	if err != nil {
		return api.Me{}, err
	}
	ready, err := h.HasEngine(ctx, user)
	if err != nil {
		return api.Me{}, err
	}
	id, err := uuid.Parse(user.ID)
	return api.Me{
		Id: id, Email: user.Email, Name: user.Name, Role: api.Role(user.Role), Bots: botIDs(bots),
		TradingReady: ready, Phone: maskPhone(user.Phone),
	}, err
}

func botIDs(bots []string) []api.BotId {
	out := make([]api.BotId, 0, len(bots))
	for _, b := range bots {
		out = append(out, api.BotId(b))
	}
	return out
}

func botNames(bots []api.BotId) []string {
	out := make([]string, 0, len(bots))
	for _, b := range bots {
		out = append(out, string(b))
	}
	return out
}

// tokens sets the refresh cookie and returns the body of a login or refresh.
func (h *Handlers) tokens(ctx context.Context, is *Issued, user *db.User) (api.SessionTokens, error) {
	_, _, _, w := clientInfo(ctx)
	me, err := h.me(ctx, user)
	if err != nil {
		return api.SessionTokens{}, err
	}
	h.setCookie(w, refreshCookie, is.RefreshToken, is.RefreshExpiry.Sub(h.Sessions.now()))
	return api.SessionTokens{AccessToken: is.AccessToken, ExpiresAt: is.AccessExpiry, User: me}, nil
}

// start signs user in on the calling browser. device is the marker the browser sent, if any.
func (h *Handlers) start(ctx context.Context, user *db.User, device string, remember bool) (api.SessionTokens, error) {
	ip, country, r, w := clientInfo(ctx)
	is, err := h.Sessions.Create(ctx, user, Device{Label: summarizeUserAgent(r.UserAgent()), IP: ip, Country: country}, remember)
	if err != nil {
		return api.SessionTokens{}, err
	}
	if !strings.HasPrefix(device, user.ID+"|") {
		device = newDevice(user.ID)
	}
	marker, err := h.Tokens.IssueDevice(device)
	if err != nil {
		return api.SessionTokens{}, err
	}
	out, err := h.tokens(ctx, is, user)
	if err != nil {
		return api.SessionTokens{}, err
	}
	h.setCookie(w, deviceCookie, marker, deviceTTL)
	h.recordAs(ctx, user.Email, audit.ActionLogin, audit.Success, map[string]string{"country": country})
	return out, nil
}

// Login starts a session. Every refusal looks the same, whether or not the email is registered.
func (h *Handlers) Login(ctx context.Context, req api.LoginRequestObject) (api.LoginResponseObject, error) {
	ip, _, r, _ := clientInfo(ctx)
	device := ""
	if c, err := r.Cookie(deviceCookie); err == nil {
		device = h.Tokens.VerifyDevice(c.Value)
	}
	user, err := h.Users.Login(ctx, Attempt{Email: req.Body.Email, Password: req.Body.Password, IP: ip, Device: device})
	var out api.SessionTokens
	if err == nil {
		out, err = h.start(ctx, user, device, deref(req.Body.Remember))
	}
	if err != nil {
		// What was typed is not recorded unless it is a known email: people paste passwords into the wrong field.
		actor := ""
		if user != nil {
			actor = user.Email
		}
		var locked *LockedError
		if errors.As(err, &locked) {
			h.recordAs(ctx, actor, audit.ActionLockout, audit.Denied, nil)
		} else if errors.Is(err, ErrBadLogin) {
			h.recordAs(ctx, actor, audit.ActionLogin, audit.Failure, nil)
		}
		return nil, h.userError(ctx, err)
	}
	return api.Login200JSONResponse(out), nil
}

func deref(b *bool) bool { return b != nil && *b }

func (h *Handlers) RefreshSession(ctx context.Context, _ api.RefreshSessionRequestObject) (api.RefreshSessionResponseObject, error) {
	ip, _, r, w := clientInfo(ctx)
	c, err := r.Cookie(refreshCookie)
	if err != nil {
		return nil, problem.ErrUnauthenticated
	}
	is, err := h.Sessions.Refresh(ctx, c.Value, ip)
	switch {
	case err == nil:
		user, err := h.Users.st.GetUser(ctx, is.UserID)
		if err != nil {
			return nil, err
		}
		out, err := h.tokens(ctx, is, &user)
		return api.RefreshSession200JSONResponse(out), err
	case errors.Is(err, ErrRefreshRace):
		return nil, problem.Err(http.StatusConflict, "refresh_race", "Refresh already in progress")
	case errors.Is(err, ErrReuseDetected):
		h.clearCookie(w, refreshCookie)
		h.record(ctx, audit.ActionReuseDetected, audit.Denied, nil)
		return nil, problem.Err(http.StatusUnauthorized, "session_revoked", "Session revoked")
	case errors.Is(err, ErrInvalidRefresh):
		h.clearCookie(w, refreshCookie)
		return nil, problem.ErrUnauthenticated
	default:
		return nil, err
	}
}

func (h *Handlers) Logout(ctx context.Context, _ api.LogoutRequestObject) (api.LogoutResponseObject, error) {
	_, _, _, w := clientInfo(ctx)
	p, err := requireSession(ctx)
	if err != nil {
		return nil, err
	}
	if _, err := h.Sessions.Revoke(ctx, p.User.ID, p.Session.ID); err != nil {
		return nil, err
	}
	h.clearCookie(w, refreshCookie)
	h.record(ctx, audit.ActionLogout, audit.Success, nil)
	return api.Logout204Response{}, nil
}

func (h *Handlers) ListSessions(ctx context.Context, _ api.ListSessionsRequestObject) (api.ListSessionsResponseObject, error) {
	p, err := requireSession(ctx)
	if err != nil {
		return nil, err
	}
	rows, err := h.Sessions.List(ctx, p.User.ID)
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
	p, err := requireSession(ctx)
	if err != nil {
		return nil, err
	}
	if err := h.Sessions.RevokeAllExcept(ctx, p.User.ID, p.Session.ID); err != nil {
		return nil, err
	}
	h.record(ctx, audit.ActionSessionRevoked, audit.Success, map[string]string{"scope": "all-others"})
	return api.RevokeAllSessions204Response{}, nil
}

func (h *Handlers) RevokeSession(ctx context.Context, req api.RevokeSessionRequestObject) (api.RevokeSessionResponseObject, error) {
	p, err := requireSession(ctx)
	if err != nil {
		return nil, err
	}
	ok, err := h.Sessions.Revoke(ctx, p.User.ID, req.Id.String())
	if err != nil {
		return nil, err
	}
	if !ok {
		return nil, problem.ErrNotFound
	}
	h.record(ctx, audit.ActionSessionRevoked, audit.Success, map[string]string{"session": req.Id.String()})
	return api.RevokeSession204Response{}, nil
}

// ChangePassword replaces the caller's own password.
func (h *Handlers) ChangePassword(ctx context.Context, req api.ChangePasswordRequestObject) (api.ChangePasswordResponseObject, error) {
	p, err := requireSession(ctx)
	if err != nil {
		return nil, err
	}
	via := "password"
	if req.Body.Code != nil {
		via = "whatsapp"
		err = h.Users.PasswordByCode(ctx, p.User, *req.Body.Code, req.Body.NewPassword, p.Session.ID)
	} else {
		current := ""
		if req.Body.CurrentPassword != nil {
			current = *req.Body.CurrentPassword
		}
		err = h.Users.ChangePassword(ctx, p.User, p.Session.ID, current, req.Body.NewPassword)
	}
	if errors.Is(err, ErrBadLogin) {
		h.record(ctx, audit.ActionPasswordChanged, audit.Failure, nil)
		// Not 401: the session is fine, and the browser would try to renew it.
		return nil, problem.Err(http.StatusUnprocessableEntity, "wrong_password", "Password sekarang salah.")
	}
	if err != nil {
		return nil, h.userError(ctx, err)
	}
	h.record(ctx, audit.ActionPasswordChanged, audit.Success, map[string]string{"via": via})
	return api.ChangePassword204Response{}, nil
}

func managedUser(u db.User, bots []string, seen int64) (api.ManagedUser, error) {
	id, err := uuid.Parse(u.ID)
	out := api.ManagedUser{
		Id: id, Email: u.Email, Name: u.Name, Role: api.Role(u.Role), Active: !u.DisabledAt.Valid,
		Bots: botIDs(bots), CreatedAt: time.Unix(u.CreatedAt, 0).UTC(),
	}
	if seen > 0 {
		t := time.Unix(seen, 0).UTC()
		out.LastSeenAt = &t
	}
	return out, err
}

// ListUsers returns every user to an admin.
func (h *Handlers) ListUsers(ctx context.Context, _ api.ListUsersRequestObject) (api.ListUsersResponseObject, error) {
	items, err := h.listUsers(ctx)
	return api.ListUsers200JSONResponse{Items: items}, err
}

func (h *Handlers) listUsers(ctx context.Context) ([]api.ManagedUser, error) {
	rows, err := h.Users.st.ListUsers(ctx)
	if err != nil {
		return nil, err
	}
	access, err := h.Users.st.ListBotAccess(ctx)
	if err != nil {
		return nil, err
	}
	bots := map[string][]string{}
	for _, a := range access {
		bots[a.UserID] = append(bots[a.UserID], a.BotID)
	}
	items := make([]api.ManagedUser, 0, len(rows))
	for _, row := range rows {
		allowed := bots[row.User.ID]
		if row.User.Role == string(api.Admin) {
			allowed = AllBots
		}
		item, err := managedUser(row.User, allowed, row.LastSeenAt)
		if err != nil {
			return nil, err
		}
		items = append(items, item)
	}
	return items, nil
}

// CreateUser adds a user. Admins cannot be created here.
func (h *Handlers) CreateUser(ctx context.Context, req api.CreateUserRequestObject) (api.CreateUserResponseObject, error) {
	bots := botNames(req.Body.Bots)
	user, err := h.Users.Create(ctx, req.Body.Email, req.Body.Name, req.Body.Password, bots)
	if err != nil {
		return nil, h.userError(ctx, err)
	}
	h.record(ctx, audit.ActionUserCreated, audit.Success, map[string]string{"user": user.Email})
	out, err := managedUser(*user, bots, 0)
	return api.CreateUser201JSONResponse(out), err
}

// UpdateUser changes the name, status or bots of a user.
func (h *Handlers) UpdateUser(ctx context.Context, req api.UpdateUserRequestObject) (api.UpdateUserResponseObject, error) {
	c := Change{Name: req.Body.Name, Active: req.Body.Active}
	if req.Body.Bots != nil {
		c.Bots = botNames(*req.Body.Bots)
	}
	id := req.Id.String()
	if err := h.Users.Update(ctx, id, c); err != nil {
		return nil, h.userError(ctx, err)
	}
	if h.AccessChanged != nil && (c.Active != nil || c.Bots != nil) {
		h.AccessChanged(ctx, id)
	}
	items, err := h.listUsers(ctx)
	if err != nil {
		return nil, err
	}
	for _, u := range items {
		if u.Id != req.Id {
			continue
		}
		detail := map[string]string{"user": u.Email}
		if c.Active != nil {
			detail["active"] = strconv.FormatBool(*c.Active)
		}
		if c.Bots != nil {
			detail["bots"] = strings.Join(c.Bots, ",")
		}
		h.record(ctx, audit.ActionUserUpdated, audit.Success, detail)
		return api.UpdateUser200JSONResponse(u), nil
	}
	return nil, sql.ErrNoRows
}

// ResetUserPassword gives a user a new password chosen by the admin.
func (h *Handlers) ResetUserPassword(ctx context.Context, req api.ResetUserPasswordRequestObject) (api.ResetUserPasswordResponseObject, error) {
	user, err := h.Users.ResetPassword(ctx, req.Id.String(), req.Body.Password)
	if err != nil {
		return nil, h.userError(ctx, err)
	}
	h.record(ctx, audit.ActionUserPassword, audit.Success, map[string]string{"user": user.Email})
	return api.ResetUserPassword204Response{}, nil
}
