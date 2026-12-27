package auth

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"errors"
	"net/mail"
	"net/netip"
	"slices"
	"strings"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

var (
	// ErrBadLogin covers an unknown email, a wrong password and a disabled user. Callers must not tell them apart.
	ErrBadLogin = errors.New("auth: bad login")
	// ErrEmail: not a usable email address.
	ErrEmail = errors.New("auth: invalid email")
	// ErrEmailTaken: another user has this email.
	ErrEmailTaken = errors.New("auth: email taken")
	// ErrNoUser: no such user.
	ErrNoUser = errors.New("auth: no such user")
	// ErrAdminUser: admins are managed with a command on the server.
	ErrAdminUser = errors.New("auth: admin is managed on the server")
)

// LockedError reports too many failed attempts.
type LockedError struct{ Until time.Time }

func (*LockedError) Error() string { return "auth: locked" }

// AllBots lists the bots an admin can hand out, which are also the bots every admin has.
var AllBots = []string{string(api.MmHunter), string(api.TrendRunner), CustomBots}

// ipThreshold is higher than the per-email one, because people behind one connection share an address.
const ipThreshold = 20

// Users manages accounts and checks logins.
type Users struct {
	st        *store.Store
	Passwords *Passwords
	Lockout   *Lockout
	Sessions  *Sessions
	tokens    *Tokens
}

// NormalizeEmail returns the form emails are stored and compared in.
func NormalizeEmail(raw string) (string, error) {
	e := strings.ToLower(strings.TrimSpace(raw))
	a, err := mail.ParseAddress(e)
	if err != nil || a.Address != e || len(e) > 254 {
		return "", ErrEmail
	}
	return e, nil
}

func emailKey(email string) string {
	h := sha256.Sum256([]byte(email))
	return "email:" + hex.EncodeToString(h[:16])
}

// ipKey groups IPv6 by /64, the smallest block a single customer gets.
func ipKey(ip string) string {
	if a, err := netip.ParseAddr(ip); err == nil && a.Is6() && !a.Is4In6() {
		if p, err := a.Prefix(64); err == nil {
			return "ip:" + p.String()
		}
	}
	return "ip:" + ip
}

// Attempt is one login. Device is the user id and device id of a browser that signed in before, if any.
type Attempt struct {
	Email, Password, IP string
	Device              string
}

// Login checks the credentials and returns the user. On failure the returned user is set only when the email exists.
func (u *Users) Login(ctx context.Context, a Attempt) (*db.User, error) {
	email := strings.ToLower(strings.TrimSpace(a.Email))
	var user *db.User
	if found, err := u.st.GetUserByEmail(ctx, email); err == nil {
		user = &found
	} else if !errors.Is(err, sql.ErrNoRows) {
		return nil, err
	}
	// A browser this user signed in with before is counted on its own. Otherwise anyone who knows
	// the email could keep its owner locked out.
	key := emailKey(email)
	if user != nil && strings.HasPrefix(a.Device, user.ID+"|") {
		key = "device:" + a.Device
	}
	ok, err := u.check(ctx, user, a.Password, limit{key, u.Lockout.Threshold}, limit{ipKey(a.IP), ipThreshold})
	if err != nil {
		return user, err
	}
	if !ok {
		return user, ErrBadLogin
	}
	return user, u.Lockout.Success(ctx, key)
}

type limit struct {
	key       string
	threshold int
}

// check compares a password under the given limits. The limits are read while holding a hashing slot, so requests
// sent at the same moment cannot all pass before the first failure is counted.
func (u *Users) check(ctx context.Context, user *db.User, password string, limits ...limit) (bool, error) {
	release, err := u.Passwords.acquire(ctx)
	if err != nil {
		return false, err
	}
	defer release()
	for _, l := range limits {
		if locked, until, err := u.Lockout.Check(ctx, l.key); err != nil {
			return false, err
		} else if locked {
			return false, &LockedError{Until: until}
		}
	}
	hash := u.Passwords.dummy
	if user != nil {
		hash = user.PasswordHash
	}
	if matches(hash, password) && user != nil && !user.DisabledAt.Valid {
		return true, nil
	}
	for _, l := range limits {
		if _, _, err := u.Lockout.Fail(ctx, l.key, l.threshold); err != nil {
			return false, err
		}
	}
	return false, nil
}

// ChangePassword replaces the caller's own password and ends every other session.
func (u *Users) ChangePassword(ctx context.Context, user *db.User, sessionID, current, next string) error {
	key := "password:" + user.ID
	ok, err := u.check(ctx, user, current, limit{key, u.Lockout.Threshold})
	if err != nil {
		return err
	}
	if !ok {
		return ErrBadLogin
	}
	if err := u.setPassword(ctx, user, next, sessionID); err != nil {
		return err
	}
	return u.Lockout.Success(ctx, key)
}

// setPassword stores a new password and ends every session except keep.
func (u *Users) setPassword(ctx context.Context, user *db.User, password, keep string) error {
	hash, err := u.Passwords.Hash(ctx, password)
	if err != nil {
		return err
	}
	return u.st.Tx(ctx, func(q *db.Queries) error {
		if err := q.SetUserPassword(ctx, db.SetUserPasswordParams{PasswordHash: hash, ID: user.ID}); err != nil {
			return err
		}
		if err := q.ClearLoginAttempt(ctx, emailKey(user.Email)); err != nil {
			return err
		}
		return u.Sessions.revokeUser(ctx, q, user.ID, keep)
	})
}

// managed returns a user an admin may change. Admins are changed on the server only.
func (u *Users) managed(ctx context.Context, id string) (*db.User, error) {
	user, err := u.st.GetUser(ctx, id)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, ErrNoUser
	}
	if err != nil {
		return nil, err
	}
	if user.Role == string(api.Admin) {
		return nil, ErrAdminUser
	}
	return &user, nil
}

// ResetPassword sets a new password for a user and ends all of the user's sessions.
func (u *Users) ResetPassword(ctx context.Context, id, password string) (*db.User, error) {
	user, err := u.managed(ctx, id)
	if err != nil {
		return nil, err
	}
	return user, u.setPassword(ctx, user, password, "")
}

// Create adds a user with the given bots.
func (u *Users) Create(ctx context.Context, email, name, password string, bots []string) (*db.User, error) {
	return u.create(ctx, email, name, password, "", string(api.User), bots)
}

// Register adds the person who signs up. The first account of the application is its admin, every later one a user
// without bots until an admin gives some.
func (u *Users) Register(ctx context.Context, email, name, password, phone string) (*db.User, error) {
	return u.create(ctx, email, name, password, phone, "", nil)
}

// create adds a user. An empty role means admin if there is nobody yet.
func (u *Users) create(ctx context.Context, email, name, password, phone, role string, bots []string) (*db.User, error) {
	email, err := NormalizeEmail(email)
	if err != nil {
		return nil, err
	}
	hash, err := u.Passwords.Hash(ctx, password)
	if err != nil {
		return nil, err
	}
	if name = strings.TrimSpace(name); name == "" {
		name, _, _ = strings.Cut(email, "@")
	}
	user := db.User{ID: uuid.NewString(), Email: email, Name: name, Role: role, PasswordHash: hash, CreatedAt: u.Sessions.now().Unix(), Phone: phone}
	return &user, u.st.Tx(ctx, func(q *db.Queries) error { // one write transaction at a time, so only one can be first
		if role == "" {
			users, err := q.CountUsers(ctx)
			if err != nil {
				return err
			}
			if user.Role = string(api.User); users == 0 {
				user.Role = string(api.Admin)
			}
		}
		n, err := q.CreateUser(ctx, db.CreateUserParams{
			ID: user.ID, Email: email, Name: name, Role: user.Role, PasswordHash: hash, CreatedAt: user.CreatedAt, Phone: phone,
		})
		if err == nil && n == 0 {
			return ErrEmailTaken
		}
		if err != nil {
			return err
		}
		return setBots(ctx, q, user.ID, bots)
	})
}

func setBots(ctx context.Context, q *db.Queries, userID string, bots []string) error {
	if err := q.ClearUserBots(ctx, userID); err != nil {
		return err
	}
	for _, b := range bots {
		if !slices.Contains(AllBots, b) {
			return errors.New("auth: unknown bot")
		}
		if err := q.AddUserBot(ctx, db.AddUserBotParams{UserID: userID, BotID: b}); err != nil {
			return err
		}
	}
	return nil
}

// Change holds the fields to update. A nil field stays as it is.
type Change struct {
	Name   *string
	Active *bool
	Bots   []string
}

// Update changes a user. Disabling ends all of the user's sessions at once.
func (u *Users) Update(ctx context.Context, id string, c Change) error {
	if _, err := u.managed(ctx, id); err != nil {
		return err
	}
	return u.st.Tx(ctx, func(q *db.Queries) error {
		user, err := q.GetUser(ctx, id)
		if err != nil {
			return err
		}
		if c.Name != nil && strings.TrimSpace(*c.Name) != "" {
			user.Name = strings.TrimSpace(*c.Name)
		}
		if c.Active != nil && *c.Active {
			user.DisabledAt = sql.NullInt64{}
		} else if c.Active != nil && !user.DisabledAt.Valid {
			user.DisabledAt = sql.NullInt64{Int64: u.Sessions.now().Unix(), Valid: true}
			if err := u.Sessions.revokeUser(ctx, q, id, ""); err != nil {
				return err
			}
		}
		if err := q.UpdateUser(ctx, db.UpdateUserParams{Name: user.Name, DisabledAt: user.DisabledAt, ID: id}); err != nil {
			return err
		}
		if c.Bots != nil {
			return setBots(ctx, q, id, c.Bots)
		}
		return nil
	})
}

// Delete removes a user with everything the gateway holds about them: sessions, bots, WhatsApp number, events and
// Exness keys. The engine stops at the next call of the supervisor, and its history is dropped after that.
func (u *Users) Delete(ctx context.Context, id string) (*db.User, error) {
	user, err := u.managed(ctx, id)
	if err != nil {
		return nil, err
	}
	return user, u.st.Tx(ctx, func(q *db.Queries) error {
		for _, step := range []func(context.Context, string) error{q.RetireEngine, q.DeleteDeskEventsOf, q.DeleteUser} {
			if err := step(ctx, id); err != nil {
				return err
			}
		}
		return q.ClearLoginAttempt(ctx, emailKey(user.Email))
	})
}

// EnsureAdmin creates an admin, or gives an existing admin a new password and enables it. It is only reachable
// from the command line on the server.
func (u *Users) EnsureAdmin(ctx context.Context, email, name, password string) (created bool, err error) {
	email, err = NormalizeEmail(email)
	if err != nil {
		return false, err
	}
	user, err := u.st.GetUserByEmail(ctx, email)
	if errors.Is(err, sql.ErrNoRows) {
		_, err = u.create(ctx, email, name, password, "", string(api.Admin), nil)
		return true, err
	}
	if err != nil {
		return false, err
	}
	if user.Role != string(api.Admin) {
		return false, ErrEmailTaken
	}
	if err := u.setPassword(ctx, &user, password, ""); err != nil {
		return false, err
	}
	return false, u.st.UpdateUser(ctx, db.UpdateUserParams{Name: user.Name, ID: user.ID})
}

// BotsOf returns the bots a user may use.
func (u *Users) BotsOf(ctx context.Context, user *db.User) ([]string, error) {
	if user.Role == string(api.Admin) {
		return AllBots, nil
	}
	return u.st.ListUserBots(ctx, user.ID)
}

func newDevice(userID string) string { return userID + "|" + rand.Text() }
