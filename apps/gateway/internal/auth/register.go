package auth

import (
	"context"
	"crypto/hmac"
	"crypto/rand"
	"database/sql"
	"errors"
	"fmt"
	"math/big"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/middleware"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

const (
	codeTTL      = 10 * time.Minute
	codeAttempts = 5
	codeSendWait = 30 * time.Second
)

// ErrCode covers a wrong, used or expired code and an unknown email. Callers must not tell them apart.
var ErrCode = errors.New("auth: bad code")

func maskPhone(phone string) string {
	if phone == "" {
		return ""
	}
	return tradingx.MaskWARecipient(phone)
}

// NewCode stores a fresh code for user, in place of an earlier one.
func (u *Users) NewCode(ctx context.Context, user *db.User) (string, error) {
	n, err := rand.Int(rand.Reader, big.NewInt(1_000_000))
	if err != nil {
		return "", err
	}
	code := fmt.Sprintf("%06d", n.Int64())
	return code, u.st.PutPasswordCode(ctx, db.PutPasswordCodeParams{
		UserID: user.ID, CodeHash: u.tokens.CodeHash(user.ID, code), ExpiresAt: u.Sessions.now().Add(codeTTL).Unix(),
	})
}

// useCode takes the code of a user away if it is the right one. Every try counts, also those sent together.
func (u *Users) useCode(ctx context.Context, userID, code string) error {
	good := false
	err := u.st.Tx(ctx, func(q *db.Queries) error {
		row, err := q.GetPasswordCode(ctx, userID)
		if errors.Is(err, sql.ErrNoRows) {
			return nil
		}
		if err != nil {
			return err
		}
		if row.Attempts >= codeAttempts || u.Sessions.now().Unix() >= row.ExpiresAt {
			return q.DeletePasswordCode(ctx, userID)
		}
		if good = hmac.Equal(row.CodeHash, u.tokens.CodeHash(userID, strings.TrimSpace(code))); good {
			return q.DeletePasswordCode(ctx, userID)
		}
		return q.CountPasswordCodeAttempt(ctx, userID)
	})
	if err == nil && !good {
		return ErrCode
	}
	return err
}

// PasswordByCode sets a new password for whoever holds the code sent to the user's WhatsApp, and ends every session
// except keep. user is nil for an email nobody has.
func (u *Users) PasswordByCode(ctx context.Context, user *db.User, code, next, keep string) error {
	if err := checkLength(next); err != nil {
		return err // the code is still good
	}
	if user == nil || user.DisabledAt.Valid {
		return ErrCode
	}
	if err := u.useCode(ctx, user.ID, code); err != nil {
		return err
	}
	return u.setPassword(ctx, user, next, keep)
}

// byEmail returns nil for an email nobody has.
func (u *Users) byEmail(ctx context.Context, email string) (*db.User, error) {
	user, err := u.st.GetUserByEmail(ctx, strings.ToLower(strings.TrimSpace(email)))
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	return &user, err
}

func tooMany(ctx context.Context, wait time.Duration) error {
	_, _, _, w := clientInfo(ctx)
	w.Header().Set("Retry-After", strconv.Itoa(int(wait.Seconds())+1))
	return problem.Err(http.StatusTooManyRequests, problem.CodeLocked, "Terlalu banyak percobaan. Coba lagi nanti.")
}

func allow(ctx context.Context, l *middleware.WindowLimiter, key string) error {
	if ok, wait := l.Allow(key); !ok {
		return tooMany(ctx, wait)
	}
	return nil
}

// Register creates an account and signs it in.
func (h *Handlers) Register(ctx context.Context, req api.RegisterRequestObject) (api.RegisterResponseObject, error) {
	phone, err := tradingx.NormalizePhone(req.Body.Phone)
	if err != nil {
		return nil, h.userError(ctx, err)
	}
	if _, err := NormalizeEmail(req.Body.Email); err != nil {
		return nil, h.userError(ctx, err)
	}
	if err := checkLength(req.Body.Password); err != nil {
		return nil, h.userError(ctx, err)
	}
	ip, _, _, _ := clientInfo(ctx)
	if err := allow(ctx, h.registerLimit, ipKey(ip)); err != nil { // typing mistakes above do not count
		return nil, err
	}
	user, err := h.Users.Register(ctx, req.Body.Email, req.Body.Name, req.Body.Password, phone)
	if err != nil {
		return nil, h.userError(ctx, err)
	}
	h.recordAs(ctx, user.Email, audit.ActionUserCreated, audit.Success, map[string]string{"user": user.Email, "role": user.Role})
	h.phoneChanged(ctx, user.ID, "", phone)
	out, err := h.start(ctx, user, "", deref(req.Body.Remember))
	if err != nil {
		return nil, err
	}
	return api.Register200JSONResponse(out), nil
}

func (h *Handlers) phoneChanged(ctx context.Context, userID, old, phone string) {
	if h.PhoneChanged == nil {
		return
	}
	if err := h.PhoneChanged(ctx, userID, old, phone); err != nil {
		h.Log.Error("notification number not updated", "err", err)
	}
}

// RequestPasswordCode sends a code to the WhatsApp number of an account. The work happens after the answer, so
// neither the answer nor its timing tells whether the email is registered.
func (h *Handlers) RequestPasswordCode(ctx context.Context, req api.RequestPasswordCodeRequestObject) (api.RequestPasswordCodeResponseObject, error) {
	ip, _, _, _ := clientInfo(ctx)
	if err := allow(ctx, h.codeIPLimit, ipKey(ip)); err != nil {
		return nil, err
	}
	if !h.WhatsAppReady(ctx) {
		return nil, problem.Err(http.StatusServiceUnavailable, "whatsapp_not_connected",
			"WhatsApp aplikasi ini belum tersambung, jadi kode belum bisa dikirim. Hubungi admin.")
	}
	h.sending.Add(1)
	go func(ctx context.Context) {
		defer h.sending.Done()
		ctx, cancel := context.WithTimeout(ctx, codeSendWait)
		defer cancel()
		h.sendCode(ctx, req.Body.Email)
	}(context.WithoutCancel(ctx))
	return api.RequestPasswordCode202Response{}, nil
}

func (h *Handlers) sendCode(ctx context.Context, email string) {
	user, err := h.Users.byEmail(ctx, email)
	if err != nil {
		h.Log.Error("password code: read user", "err", err)
		return
	}
	if user == nil || user.DisabledAt.Valid || user.Phone == "" {
		return
	}
	if ok, _ := h.codeUserLimit.Allow(user.ID); !ok {
		h.recordAs(ctx, user.Email, audit.ActionPasswordCode, audit.Denied, nil)
		return
	}
	code, err := h.Users.NewCode(ctx, user)
	if err != nil {
		h.Log.Error("password code: store", "err", err)
		return
	}
	text := "Kode ganti password Nyxholm Desk: " + code + ". Berlaku 10 menit. Jangan berikan kode ini kepada siapa pun. " +
		"Bila Anda tidak memintanya, abaikan pesan ini."
	if reason := h.SendWhatsApp(ctx, user.Phone, text); reason != "" {
		h.recordAs(ctx, user.Email, audit.ActionPasswordCode, audit.Failure, map[string]string{"reason": reason})
		return
	}
	h.recordAs(ctx, user.Email, audit.ActionPasswordCode, audit.Success, nil)
}

// WaitSent waits for codes being sent (shutdown and tests).
func (s *Service) WaitSent() { s.sending.Wait() }

// ResetPassword sets a new password with a code. A wrong code and an unknown email look the same.
func (h *Handlers) ResetPassword(ctx context.Context, req api.ResetPasswordRequestObject) (api.ResetPasswordResponseObject, error) {
	ip, _, _, _ := clientInfo(ctx)
	key := ipKey(ip)
	if locked, until, err := h.Users.Lockout.Check(ctx, key); err != nil {
		return nil, err
	} else if locked {
		return nil, h.userError(ctx, &LockedError{Until: until})
	}
	user, err := h.Users.byEmail(ctx, req.Body.Email)
	if err != nil {
		return nil, err
	}
	actor := ""
	if user != nil {
		actor = user.Email
	}
	err = h.Users.PasswordByCode(ctx, user, req.Body.Code, req.Body.NewPassword, "")
	if errors.Is(err, ErrCode) {
		if _, _, err := h.Users.Lockout.Fail(ctx, key, ipThreshold); err != nil {
			return nil, err
		}
		h.recordAs(ctx, actor, audit.ActionPasswordChanged, audit.Failure, map[string]string{"via": "whatsapp"})
	}
	if err != nil {
		return nil, h.userError(ctx, err)
	}
	h.recordAs(ctx, actor, audit.ActionPasswordChanged, audit.Success, map[string]string{"via": "whatsapp"})
	return api.ResetPassword204Response{}, nil
}

// ChangePhone sets the caller's own number. It asks for the password, because whoever has the number can set one.
func (h *Handlers) ChangePhone(ctx context.Context, req api.ChangePhoneRequestObject) (api.ChangePhoneResponseObject, error) {
	p, err := requireSession(ctx)
	if err != nil {
		return nil, err
	}
	phone, err := tradingx.NormalizePhone(req.Body.Phone)
	if err != nil {
		return nil, h.userError(ctx, err)
	}
	key := "password:" + p.User.ID
	ok, err := h.Users.check(ctx, p.User, req.Body.CurrentPassword, limit{key, h.Users.Lockout.Threshold})
	if err != nil {
		return nil, h.userError(ctx, err)
	}
	if !ok {
		h.record(ctx, audit.ActionPhoneChanged, audit.Failure, nil)
		return nil, problem.Err(http.StatusUnprocessableEntity, "wrong_password", "Password sekarang salah.")
	}
	old, user := p.User.Phone, *p.User
	user.Phone = phone
	err = h.Users.st.Tx(ctx, func(q *db.Queries) error {
		if err := q.DeletePasswordCode(ctx, user.ID); err != nil { // sent to the old number
			return err
		}
		if err := q.ClearLoginAttempt(ctx, key); err != nil {
			return err
		}
		return q.SetUserPhone(ctx, db.SetUserPhoneParams{Phone: phone, ID: user.ID})
	})
	if err != nil {
		return nil, err
	}
	h.phoneChanged(ctx, user.ID, old, phone)
	h.record(ctx, audit.ActionPhoneChanged, audit.Success, map[string]string{"to": maskPhone(phone)})
	me, err := h.me(ctx, &user)
	return api.ChangePhone200JSONResponse(me), err
}
