package monitor

import (
	"context"
	"crypto/ecdh"
	"crypto/rand"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"time"

	webpush "github.com/SherClockHolmes/webpush-go"
	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
)

// Notification is an in-app notification (and the payload of a push).
type Notification struct {
	ID       string `json:"id"`
	At       int64  `json:"at"`
	Kind     string `json:"kind"`     // monitor | uptime | backup | domain
	Severity string `json:"severity"` // warning | danger | success
	Title    string `json:"title"`
	Body     string `json:"body"`
	Ref      string `json:"ref,omitempty"`
	Read     bool   `json:"read"`
}

// NotifySettings control channels and quiet hours (SET-04), hours in WIB.
type NotifySettings struct {
	Push       bool `json:"push"`
	Email      bool `json:"email"`
	QuietStart int  `json:"quietStart"` // hour 0-23, -1 = off
	QuietEnd   int  `json:"quietEnd"`
}

// DefaultNotifySettings are the initial settings.
func DefaultNotifySettings() NotifySettings {
	return NotifySettings{Push: true, QuietStart: -1, QuietEnd: -1}
}

// EmailSender sends alert email through the parent Gmail account (wired when the Gmail scope exists, Phase 5).
type EmailSender interface {
	Send(ctx context.Context, subject, body string) error
}

// Notifier stores notifications and fans them out to Web Push (MON-07, GLB-03).
type Notifier struct {
	DB    *sql.DB
	Env   *crypto.Envelope
	Log   *slog.Logger
	HTTP  *http.Client
	Email EmailSender
	Mail  string // VAPID subject (mailto:)
	now   func() time.Time

	pub, priv string
}

// NewNotifier creates a notifier; VAPID keys are generated once and kept sealed in the database.
func NewNotifier(db *sql.DB, env *crypto.Envelope, log *slog.Logger, hc *http.Client, subject string) *Notifier {
	return &Notifier{DB: db, Env: env, Log: log, HTTP: hc, Mail: subject, now: time.Now}
}

// vapid loads or creates the VAPID key pair.
func (n *Notifier) vapid(ctx context.Context) (pub, priv string, err error) {
	if n.pub != "" {
		return n.pub, n.priv, nil
	}
	var blob []byte
	err = n.DB.QueryRowContext(ctx, `SELECT blob FROM mon_kv WHERE name='vapid'`).Scan(&blob)
	switch {
	case err == nil:
		plain, oerr := n.Env.Open(blob, []byte("kv:vapid"))
		if oerr != nil {
			return "", "", oerr
		}
		var k struct{ Pub, Priv string }
		if err := json.Unmarshal(plain, &k); err != nil {
			return "", "", err
		}
		n.pub, n.priv = k.Pub, k.Priv
		return n.pub, n.priv, nil
	case errors.Is(err, sql.ErrNoRows):
	default:
		return "", "", err
	}
	sk, err := ecdh.P256().GenerateKey(rand.Reader)
	if err != nil {
		return "", "", err
	}
	n.pub = base64.RawURLEncoding.EncodeToString(sk.PublicKey().Bytes())
	n.priv = base64.RawURLEncoding.EncodeToString(sk.Bytes())
	plain, _ := json.Marshal(struct{ Pub, Priv string }{n.pub, n.priv})
	sealed, err := n.Env.Seal(plain, []byte("kv:vapid"))
	if err != nil {
		return "", "", err
	}
	if _, err := n.DB.ExecContext(ctx, `INSERT OR IGNORE INTO mon_kv(name, blob) VALUES('vapid', ?)`, sealed); err != nil {
		return "", "", err
	}
	return n.pub, n.priv, nil
}

// PublicKey is what the browser needs to subscribe.
func (n *Notifier) PublicKey(ctx context.Context) (string, error) {
	p, _, err := n.vapid(ctx)
	return p, err
}

// Subscribe stores a push subscription.
func (n *Notifier) Subscribe(ctx context.Context, endpoint, p256dh, auth string) error {
	_, err := n.DB.ExecContext(ctx, `INSERT INTO push_subs(endpoint,p256dh,auth,created_at) VALUES(?,?,?,?)
		ON CONFLICT(endpoint) DO UPDATE SET p256dh=excluded.p256dh, auth=excluded.auth`, endpoint, p256dh, auth, n.now().Unix())
	return err
}

// Unsubscribe removes a subscription.
func (n *Notifier) Unsubscribe(ctx context.Context, endpoint string) error {
	_, err := n.DB.ExecContext(ctx, `DELETE FROM push_subs WHERE endpoint=?`, endpoint)
	return err
}

// Settings reads notification settings.
func (n *Notifier) Settings(ctx context.Context) NotifySettings {
	var b []byte
	if err := n.DB.QueryRowContext(ctx, `SELECT blob FROM mon_kv WHERE name='notify_settings'`).Scan(&b); err != nil {
		return DefaultNotifySettings()
	}
	s := DefaultNotifySettings()
	_ = json.Unmarshal(b, &s)
	return s
}

// SetSettings stores notification settings.
func (n *Notifier) SetSettings(ctx context.Context, s NotifySettings) error {
	b, _ := json.Marshal(s)
	_, err := n.DB.ExecContext(ctx, `INSERT INTO mon_kv(name, blob) VALUES('notify_settings', ?) ON CONFLICT(name) DO UPDATE SET blob=excluded.blob`, b)
	return err
}

// Quiet reports whether t falls in the quiet hours (Asia/Jakarta); ranges may wrap midnight.
func (s NotifySettings) Quiet(t time.Time) bool {
	if s.QuietStart < 0 || s.QuietEnd < 0 || s.QuietStart == s.QuietEnd {
		return false
	}
	loc, err := time.LoadLocation("Asia/Jakarta")
	if err != nil {
		loc = time.FixedZone("WIB", 7*3600)
	}
	h := t.In(loc).Hour()
	if s.QuietStart < s.QuietEnd {
		return h >= s.QuietStart && h < s.QuietEnd
	}
	return h >= s.QuietStart || h < s.QuietEnd
}

func isDedupedKind(kind string) bool {
	switch kind {
	case "monitor", "uptime", "backup", "domain":
		return true
	}
	return false
}

// Notify records the notification and sends push (unless quiet hours; recovery and danger still stored in-app).
func (n *Notifier) Notify(ctx context.Context, kind, severity, title, body, ref string) {
	id := uuid.NewString()
	at := n.now()
	if isDedupedKind(kind) {
		var recent int
		if err := n.DB.QueryRowContext(ctx,
			`SELECT COUNT(*) FROM notifications WHERE kind=? AND severity=? AND title=? AND ref=? AND at>?`,
			kind, severity, title, ref, at.Add(-Cooldown).Unix(),
		).Scan(&recent); err == nil && recent > 0 {
			return
		}
	}
	if _, err := n.DB.ExecContext(ctx, `INSERT INTO notifications(id, at, kind, severity, title, body, ref) VALUES(?,?,?,?,?,?,?)`, id, at.Unix(), kind, severity, title, body, ref); err != nil {
		n.Log.Error("notification insert failed")
		return
	}
	s := n.Settings(ctx)
	if s.Push && !s.Quiet(at) {
		n.push(ctx, Notification{ID: id, At: at.Unix(), Kind: kind, Severity: severity, Title: title, Body: body, Ref: ref})
	}
	if s.Email && n.Email != nil && (severity == "warning" || severity == "danger") && !s.Quiet(at) {
		if err := n.Email.Send(ctx, title, body); err != nil {
			n.Log.Warn("alert email failed")
		}
	}
}

func (n *Notifier) push(ctx context.Context, note Notification) {
	pub, priv, err := n.vapid(ctx)
	if err != nil {
		n.Log.Error("vapid unavailable")
		return
	}
	rows, err := n.DB.QueryContext(ctx, `SELECT endpoint, p256dh, auth FROM push_subs`)
	if err != nil {
		return
	}
	type sub struct{ ep, k, a string }
	var subs []sub
	for rows.Next() {
		var s sub
		if rows.Scan(&s.ep, &s.k, &s.a) == nil {
			subs = append(subs, s)
		}
	}
	_ = rows.Close()
	payload, _ := json.Marshal(map[string]string{"title": note.Title, "body": note.Body, "tag": note.Ref, "severity": note.Severity})
	for _, s := range subs {
		resp, err := webpush.SendNotificationWithContext(ctx, payload, &webpush.Subscription{Endpoint: s.ep, Keys: webpush.Keys{P256dh: s.k, Auth: s.a}},
			&webpush.Options{Subscriber: n.Mail, VAPIDPublicKey: pub, VAPIDPrivateKey: priv, TTL: 3600, HTTPClient: n.HTTP, Urgency: webpush.UrgencyHigh})
		if err != nil {
			n.Log.Warn("push failed")
			continue
		}
		if resp.StatusCode == http.StatusGone || resp.StatusCode == http.StatusNotFound { // subscription expired
			_ = n.Unsubscribe(ctx, s.ep)
		}
		_ = resp.Body.Close()
	}
}

// List returns notifications newest first.
func (n *Notifier) List(ctx context.Context, limit int, unreadOnly bool) ([]Notification, int, error) {
	q := `SELECT id, at, kind, severity, title, body, ref, read FROM notifications`
	if unreadOnly {
		q += ` WHERE read=0`
	}
	rows, err := n.DB.QueryContext(ctx, q+` ORDER BY at DESC, id DESC LIMIT ?`, limit)
	if err != nil {
		return nil, 0, err
	}
	defer func() { _ = rows.Close() }()
	var out []Notification
	for rows.Next() {
		var x Notification
		var read int
		if err := rows.Scan(&x.ID, &x.At, &x.Kind, &x.Severity, &x.Title, &x.Body, &x.Ref, &read); err != nil {
			return nil, 0, err
		}
		x.Read = read == 1
		out = append(out, x)
	}
	var unread int
	_ = n.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM notifications WHERE read=0`).Scan(&unread)
	return out, unread, rows.Err()
}

// MarkRead marks one (or all when id == "") notifications read.
func (n *Notifier) MarkRead(ctx context.Context, id string) error {
	if id == "" {
		_, err := n.DB.ExecContext(ctx, `UPDATE notifications SET read=1 WHERE read=0`)
		return err
	}
	_, err := n.DB.ExecContext(ctx, `UPDATE notifications SET read=1 WHERE id=?`, id)
	return err
}

// Prune keeps 90 days of notifications.
func (n *Notifier) Prune(ctx context.Context) {
	_, _ = n.DB.ExecContext(ctx, `DELETE FROM notifications WHERE at < ?`, n.now().Add(-90*24*time.Hour).Unix())
}
