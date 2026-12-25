// Package mailx holds the gateway-side Mail features that cannot live in the browser: undo-send and scheduled send (the browser may
// be closed), snooze returns, new-mail notifications, the settings they share, and the remote-image proxy (blueprint §6).
package mailx

import (
	"context"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/gapi"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/integrations"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/outlookx"
)

// MaxBodyBytes bounds an outbox request body (base64 inflates a 25 MB message by a third).
const MaxBodyBytes = 40 << 20

// Errors.
var (
	ErrNotFound = errors.New("mailx: not found")
	ErrInvalid  = errors.New("mailx: invalid request")
)

// Notifier is the subset of the monitor notifier used here.
type Notifier interface {
	Notify(ctx context.Context, kind, severity, title, body, ref string)
}

// Caller performs allowlisted Google calls.
type Caller interface {
	Do(ctx context.Context, q gapi.Request) (*gapi.Response, error)
}

// OutlookCaller performs Microsoft Graph Mail operations for Outlook accounts.
type OutlookCaller interface {
	SendMIME(ctx context.Context, account, rawB64url string) error
	ModifyThread(ctx context.Context, account, conversationID string, addLabels, removeLabels []string) error
}

// Accounts lists the linked Mail accounts.
type Accounts interface {
	List(ctx context.Context) ([]integrations.Record, error)
}

// Service is the Mail job runner and store.
type Service struct {
	// Topic is the Pub/Sub topic for Gmail push (empty = polling only).
	Topic   string
	DB      *sql.DB
	Env     *crypto.Envelope
	API     Caller
	Outlook OutlookCaller
	N       Notifier
	Ints    Accounts
	Now     func() time.Time
	// MaxRaw bounds a queued message (Gmail's own limit is 25 MB of attachments; base64 inflates it).
	MaxRaw int
}

// New returns a Service.
func New(db *sql.DB, env *crypto.Envelope, api Caller, n Notifier, ints Accounts) *Service {
	return &Service{DB: db, Env: env, API: api, N: n, Ints: ints, Now: time.Now, MaxRaw: 40 << 20}
}

func (s *Service) isOutlookAccount(ctx context.Context, accountID string) bool {
	if s.Outlook == nil || s.Ints == nil {
		return false
	}
	list, err := s.Ints.List(ctx)
	if err != nil {
		return false
	}
	for _, rec := range list {
		if rec.ID == accountID {
			return rec.Provider == integrations.ProviderOutlook
		}
	}
	return false
}

func aad(id string) []byte { return []byte("mail:outbox:" + id) }

// ---------------------------------------------------------------------------------------------------------------- outbox

// OutboxItem is a queued message without its body.
type OutboxItem struct {
	ID        string `json:"id"`
	Account   string `json:"account"`
	SendAt    int64  `json:"sendAt"`
	Scheduled bool   `json:"scheduled"`
	Status    string `json:"status"`
	Subject   string `json:"subject"`
	Error     string `json:"error,omitempty"`
}

// Enqueue stores a ready-to-send RFC 822 message (base64url) to leave at sendAt (undo window or a scheduled time).
func (s *Service) Enqueue(ctx context.Context, account, rawB64url, threadID, subject string, sendAt time.Time, scheduled bool) (string, error) {
	if account == "" || rawB64url == "" || len(rawB64url) > s.MaxRaw || len(subject) > 300 {
		return "", ErrInvalid
	}
	if _, err := base64.RawURLEncoding.DecodeString(strings.TrimRight(rawB64url, "=")); err != nil {
		return "", ErrInvalid
	}
	if sendAt.Before(s.Now().Add(-time.Minute)) {
		sendAt = s.Now()
	}
	if sendAt.After(s.Now().AddDate(1, 0, 0)) {
		return "", ErrInvalid
	}
	id := uuid.NewString()
	enc, err := s.Env.Seal([]byte(rawB64url), aad(id))
	if err != nil {
		return "", err
	}
	sch := 0
	if scheduled {
		sch = 1
	}
	_, err = s.DB.ExecContext(ctx, `INSERT INTO mail_outbox(id,account,enc_raw,thread_id,send_at,scheduled,subject,created_at) VALUES(?,?,?,?,?,?,?,?)`, id, account, enc, threadID, sendAt.Unix(), sch, subject, s.Now().Unix())
	return id, err
}

// Cancel withdraws a pending message (undo send, MAIL-25) — only while it has not started sending.
func (s *Service) Cancel(ctx context.Context, id string) error {
	res, err := s.DB.ExecContext(ctx, `UPDATE mail_outbox SET status='cancelled' WHERE id=? AND status='pending'`, id)
	if err != nil {
		return err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return ErrNotFound
	}
	return nil
}

// Outbox lists pending and recent items.
func (s *Service) Outbox(ctx context.Context) ([]OutboxItem, error) {
	rows, err := s.DB.QueryContext(ctx, `SELECT id,account,send_at,scheduled,status,subject,error FROM mail_outbox WHERE status IN ('pending','sending','failed') OR (status='sent' AND sent_at > ?) ORDER BY send_at DESC LIMIT 100`, s.Now().Add(-time.Hour).Unix())
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []OutboxItem{}
	for rows.Next() {
		var o OutboxItem
		var sch int
		if err := rows.Scan(&o.ID, &o.Account, &o.SendAt, &sch, &o.Status, &o.Subject, &o.Error); err != nil {
			return nil, err
		}
		o.Scheduled = sch == 1
		out = append(out, o)
	}
	return out, rows.Err()
}

// SendDue sends everything due. A message more than two minutes overdue (gateway was down) is still sent and announced (MAIL-26).
func (s *Service) SendDue(ctx context.Context) (int, error) {
	now := s.Now()
	rows, err := s.DB.QueryContext(ctx, `SELECT id,account,enc_raw,thread_id,send_at,scheduled,subject,attempts FROM mail_outbox WHERE status='pending' AND send_at <= ? ORDER BY send_at LIMIT 20`, now.Unix())
	if err != nil {
		return 0, err
	}
	type job struct {
		id, account, thread, subject string
		enc                          []byte
		at                           int64
		sched                        bool
		attempts                     int
	}
	var jobs []job
	for rows.Next() {
		var j job
		var sch int
		if err := rows.Scan(&j.id, &j.account, &j.enc, &j.thread, &j.at, &sch, &j.subject, &j.attempts); err != nil {
			_ = rows.Close()
			return 0, err
		}
		j.sched = sch == 1
		jobs = append(jobs, j)
	}
	_ = rows.Close()
	sent := 0
	for _, j := range jobs {
		res, err := s.DB.ExecContext(ctx, `UPDATE mail_outbox SET status='sending', attempts=attempts+1 WHERE id=? AND status='pending'`, j.id)
		if err != nil {
			return sent, err
		}
		if n, _ := res.RowsAffected(); n == 0 {
			continue // cancelled between the SELECT and now
		}
		raw, err := s.Env.Open(j.enc, aad(j.id))
		if err != nil {
			s.fail(ctx, j.id, j.subject, "unreadable", true)
			continue
		}
		body := map[string]string{"raw": string(raw)}
		if j.thread != "" {
			body["threadId"] = j.thread
		}
		b, _ := json.Marshal(body)
		resp, err := s.API.Do(ctx, gapi.Request{Account: j.account, Product: gapi.Gmail, Method: "POST", Path: "/users/me/messages/send", Body: b, ContentType: "application/json"})
		switch {
		case err != nil:
			s.retryOrFail(ctx, j.id, j.subject, j.attempts+1, errMsg(err))
		case resp.Status/100 != 2:
			s.retryOrFail(ctx, j.id, j.subject, j.attempts+1, fmt.Sprintf("google %d", resp.Status))
		default:
			_, _ = s.DB.ExecContext(ctx, `UPDATE mail_outbox SET status='sent', sent_at=?, enc_raw=x'' WHERE id=?`, now.Unix(), j.id)
			sent++
			if late := now.Unix() - j.at; late > 120 && j.sched {
				s.N.Notify(ctx, "mail.late", "warning", "Scheduled email sent late", fmt.Sprintf("“%s” was due %d min ago (the gateway was offline) and has now been sent.", j.subject, late/60), "/mail")
			}
		}
	}
	return sent, nil
}

func errMsg(err error) string {
	if errors.Is(err, gapi.ErrReconnect) {
		return "reconnect"
	}
	return "unavailable"
}

func (s *Service) retryOrFail(ctx context.Context, id, subject string, attempts int, why string) {
	if attempts < 3 && why != "reconnect" {
		_, _ = s.DB.ExecContext(ctx, `UPDATE mail_outbox SET status='pending', send_at=?, error=? WHERE id=?`, s.Now().Add(30*time.Second).Unix(), why, id)
		return
	}
	s.fail(ctx, id, subject, why, false)
}

func (s *Service) fail(ctx context.Context, id, subject, why string, _ bool) {
	_, _ = s.DB.ExecContext(ctx, `UPDATE mail_outbox SET status='failed', error=? WHERE id=?`, why, id)
	s.N.Notify(ctx, "mail.failed", "danger", "Email could not be sent", fmt.Sprintf("“%s”: %s", subject, why), "/mail")
}

// ---------------------------------------------------------------------------------------------------------------- snooze

// SnoozeItem is a thread waiting to return to the Inbox.
type SnoozeItem struct {
	ID      string `json:"id"`
	Account string `json:"account"`
	Thread  string `json:"threadId"`
	Until   int64  `json:"until"`
}

// Snooze schedules `thread` to come back to the Inbox at `until` (MAIL-31). The caller already removed INBOX and added the label.
func (s *Service) Snooze(ctx context.Context, account, thread, labelID string, until time.Time) (string, error) {
	if account == "" || thread == "" || labelID == "" || until.Before(s.Now()) || until.After(s.Now().AddDate(1, 0, 0)) {
		return "", ErrInvalid
	}
	id := uuid.NewString()
	_, err := s.DB.ExecContext(ctx, `INSERT INTO mail_snooze(id,account,thread_id,label_id,until) VALUES(?,?,?,?,?)`, id, account, thread, labelID, until.Unix())
	return id, err
}

// Unsnooze cancels a snooze (the caller restores the labels).
func (s *Service) Unsnooze(ctx context.Context, id string) error {
	res, err := s.DB.ExecContext(ctx, `UPDATE mail_snooze SET status='cancelled' WHERE id=? AND status='pending'`, id)
	if err != nil {
		return err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return ErrNotFound
	}
	return nil
}

// Snoozed lists pending snoozes.
func (s *Service) Snoozed(ctx context.Context) ([]SnoozeItem, error) {
	rows, err := s.DB.QueryContext(ctx, `SELECT id,account,thread_id,until FROM mail_snooze WHERE status='pending' ORDER BY until`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []SnoozeItem{}
	for rows.Next() {
		var x SnoozeItem
		if err := rows.Scan(&x.ID, &x.Account, &x.Thread, &x.Until); err != nil {
			return nil, err
		}
		out = append(out, x)
	}
	return out, rows.Err()
}

// ReturnDue puts due threads back in the Inbox as unread and drops the snooze label.
func (s *Service) ReturnDue(ctx context.Context) (int, error) {
	rows, err := s.DB.QueryContext(ctx, `SELECT id,account,thread_id,label_id FROM mail_snooze WHERE status='pending' AND until <= ? LIMIT 50`, s.Now().Unix())
	if err != nil {
		return 0, err
	}
	type job struct{ id, account, thread, label string }
	var jobs []job
	for rows.Next() {
		var j job
		if err := rows.Scan(&j.id, &j.account, &j.thread, &j.label); err != nil {
			_ = rows.Close()
			return 0, err
		}
		jobs = append(jobs, j)
	}
	_ = rows.Close()
	n := 0
	for _, j := range jobs {
		if s.isOutlookAccount(ctx, j.account) {
			err := s.Outlook.ModifyThread(ctx, j.account, j.thread, []string{"INBOX", "UNREAD"}, []string{j.label})
			if err != nil && !errors.Is(err, outlookx.ErrNotFound) {
				continue
			}
			_, _ = s.DB.ExecContext(ctx, `UPDATE mail_snooze SET status='done' WHERE id=?`, j.id)
			n++
			if err == nil {
				s.N.Notify(ctx, "mail.snooze", "info", "Snoozed email is back", "A snoozed conversation returned to your Inbox.", "/mail")
			}
			continue
		}
		b, _ := json.Marshal(map[string]any{"addLabelIds": []string{"INBOX", "UNREAD"}, "removeLabelIds": []string{j.label}})
		resp, err := s.API.Do(ctx, gapi.Request{Account: j.account, Product: gapi.Gmail, Method: "POST", Path: "/users/me/threads/" + url.PathEscape(j.thread) + "/modify", Body: b, ContentType: "application/json"})
		if err != nil || (resp.Status/100 != 2 && resp.Status != 404) {
			continue // try again on the next tick
		}
		_, _ = s.DB.ExecContext(ctx, `UPDATE mail_snooze SET status='done' WHERE id=?`, j.id)
		n++
		if resp.Status/100 == 2 {
			s.N.Notify(ctx, "mail.snooze", "info", "Snoozed email is back", "A snoozed conversation returned to your Inbox.", "/mail")
		}
	}
	return n, nil
}

// ---------------------------------------------------------------------------------------------------------------- settings

// AccountSettings controls new-mail notifications per account (MAIL-36).
type AccountSettings struct {
	Push        bool `json:"push"`
	PrimaryOnly bool `json:"primaryOnly"`
}

// Settings is everything Mail keeps on the gateway.
type Settings struct {
	UndoSeconds int                        `json:"undoSeconds"`
	Accounts    map[string]AccountSettings `json:"accounts"`
}

// DefaultSettings: 10 second undo window, push for every account, Primary category only.
func DefaultSettings() Settings {
	return Settings{UndoSeconds: 10, Accounts: map[string]AccountSettings{}}
}

// GetSettings returns stored settings with defaults filled in.
func (s *Service) GetSettings(ctx context.Context) Settings {
	out := DefaultSettings()
	var raw string
	if s.DB.QueryRowContext(ctx, `SELECT v FROM mail_kv WHERE k='settings'`).Scan(&raw) == nil {
		_ = json.Unmarshal([]byte(raw), &out)
	}
	if out.UndoSeconds < 5 || out.UndoSeconds > 30 {
		out.UndoSeconds = 10
	}
	if out.Accounts == nil {
		out.Accounts = map[string]AccountSettings{}
	}
	return out
}

func (s Settings) forAccount(id string) AccountSettings {
	if a, ok := s.Accounts[id]; ok {
		return a
	}
	return AccountSettings{Push: true, PrimaryOnly: true}
}

// PutSettings validates and stores settings (undo delay 5–30 s).
func (s *Service) PutSettings(ctx context.Context, in Settings) error {
	if in.UndoSeconds < 5 || in.UndoSeconds > 30 || len(in.Accounts) > 20 {
		return ErrInvalid
	}
	b, _ := json.Marshal(in)
	_, err := s.DB.ExecContext(ctx, `INSERT INTO mail_kv(k,v) VALUES('settings',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v`, string(b))
	return err
}

// ---------------------------------------------------------------------------------------------------------------- new mail

var categoryLabels = map[string]bool{"CATEGORY_SOCIAL": true, "CATEGORY_PROMOTIONS": true, "CATEGORY_UPDATES": true, "CATEGORY_FORUMS": true}

// WatchTick looks for new Inbox mail in every account since the last history id and raises a notification per message (max 5 per
// account per tick). Polling every minute stands in for Pub/Sub push, which needs a public HTTPS hook (MAIL-04 fallback).
func (s *Service) WatchTick(ctx context.Context) (int, error) {
	accs, err := s.Ints.List(ctx)
	if err != nil {
		return 0, err
	}
	set := s.GetSettings(ctx)
	total := 0
	for _, a := range accs {
		if a.Provider != integrations.ProviderGmail || a.Status != integrations.StatusOK {
			continue
		}
		var hist string
		_ = s.DB.QueryRowContext(ctx, `SELECT history_id FROM mail_watch WHERE account=?`, a.ID).Scan(&hist)
		if hist == "" {
			s.baseline(ctx, a.ID)
			continue
		}
		resp, err := s.API.Do(ctx, gapi.Request{Account: a.ID, Product: gapi.Gmail, Method: "GET", Path: "/users/me/history", RawQuery: url.Values{"startHistoryId": {hist}, "historyTypes": {"messageAdded"}}.Encode()})
		if err != nil {
			continue
		}
		if resp.Status == 404 { // history expired: restart from now
			s.baseline(ctx, a.ID)
			continue
		}
		if resp.Status != 200 {
			continue
		}
		var h struct {
			HistoryID string `json:"historyId"`
			History   []struct {
				MessagesAdded []struct {
					Message struct {
						ID       string   `json:"id"`
						LabelIDs []string `json:"labelIds"`
					} `json:"message"`
				} `json:"messagesAdded"`
			} `json:"history"`
		}
		if json.Unmarshal(resp.Body, &h) != nil {
			continue
		}
		cfg := set.forAccount(a.ID)
		sent := 0
		for _, rec := range h.History {
			for _, ma := range rec.MessagesAdded {
				labels := map[string]bool{}
				for _, l := range ma.Message.LabelIDs {
					labels[l] = true
				}
				if !labels["INBOX"] || labels["SENT"] || labels["DRAFT"] || !cfg.Push || sent >= 5 {
					continue
				}
				if cfg.PrimaryOnly {
					skip := false
					for l := range labels {
						skip = skip || categoryLabels[l]
					}
					if skip {
						continue
					}
				}
				from, subject := s.headers(ctx, a.ID, ma.Message.ID)
				s.N.Notify(ctx, "mail.new", "info", from, subject, "/mail?account="+a.ID)
				sent++
				total++
			}
		}
		if h.HistoryID != "" {
			_, _ = s.DB.ExecContext(ctx, `INSERT INTO mail_watch(account,history_id) VALUES(?,?) ON CONFLICT(account) DO UPDATE SET history_id=excluded.history_id`, a.ID, h.HistoryID)
		}
	}
	return total, nil
}

func (s *Service) baseline(ctx context.Context, account string) {
	resp, err := s.API.Do(ctx, gapi.Request{Account: account, Product: gapi.Gmail, Method: "GET", Path: "/users/me/profile"})
	if err != nil || resp.Status != 200 {
		return
	}
	var p struct {
		HistoryID string `json:"historyId"`
	}
	if json.Unmarshal(resp.Body, &p) == nil && p.HistoryID != "" {
		_, _ = s.DB.ExecContext(ctx, `INSERT INTO mail_watch(account,history_id) VALUES(?,?) ON CONFLICT(account) DO UPDATE SET history_id=excluded.history_id`, account, p.HistoryID)
	}
}

func (s *Service) headers(ctx context.Context, account, id string) (from, subject string) {
	from, subject = "New email", ""
	resp, err := s.API.Do(ctx, gapi.Request{Account: account, Product: gapi.Gmail, Method: "GET", Path: "/users/me/messages/" + url.PathEscape(id), RawQuery: "format=metadata&metadataHeaders=From&metadataHeaders=Subject"})
	if err != nil || resp.Status != 200 {
		return
	}
	var m struct {
		Payload struct {
			Headers []struct{ Name, Value string } `json:"headers"`
		} `json:"payload"`
	}
	if json.Unmarshal(resp.Body, &m) != nil {
		return
	}
	for _, h := range m.Payload.Headers {
		switch strings.ToLower(h.Name) {
		case "from":
			from = trim(h.Value, 80)
		case "subject":
			subject = trim(h.Value, 160)
		}
	}
	return
}

func trim(s string, n int) string {
	s = strings.Map(func(r rune) rune {
		if r < 32 {
			return ' '
		}
		return r
	}, s)
	if len(s) > n {
		return s[:n]
	}
	return s
}

// Run drives the jobs: outbox every 5 s, snooze returns every 30 s, new-mail watch every minute.
func (s *Service) Run(ctx context.Context) {
	if s.Topic != "" {
		_ = s.RenewWatches(ctx)
	}
	t := time.NewTicker(5 * time.Second)
	defer t.Stop()
	i := 0
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			i++
			_, _ = s.SendDue(ctx)
			if i%6 == 0 {
				_, _ = s.ReturnDue(ctx)
			}
			if i%12 == 0 {
				_, _ = s.WatchTick(ctx)
			}
			if s.Topic != "" && i%4320 == 0 { // every 6 hours: Gmail watches expire after 7 days
				_ = s.RenewWatches(ctx)
			}
		}
	}
}

// RenewWatches asks Gmail to publish inbox changes of every account to the Pub/Sub topic (MAIL-04). Accounts whose watch is still
// valid for more than a day are skipped. Polling keeps working as the fallback.
func (s *Service) RenewWatches(ctx context.Context) error {
	if s.Topic == "" {
		return nil
	}
	accs, err := s.Ints.List(ctx)
	if err != nil {
		return err
	}
	for _, a := range accs {
		if a.Provider != integrations.ProviderGmail || a.Status != integrations.StatusOK {
			continue
		}
		key := "watch_exp:" + a.ID
		var exp string
		_ = s.DB.QueryRowContext(ctx, `SELECT v FROM mail_kv WHERE k=?`, key).Scan(&exp)
		if ms, _ := strconv.ParseInt(exp, 10, 64); ms/1000 > s.Now().Add(24*time.Hour).Unix() {
			continue
		}
		body, _ := json.Marshal(map[string]any{"topicName": s.Topic, "labelIds": []string{"INBOX"}, "labelFilterBehavior": "INCLUDE"})
		res, err := s.API.Do(ctx, gapi.Request{Account: a.ID, Product: gapi.Gmail, Method: "POST", Path: "/users/me/watch", Body: body, ContentType: "application/json"})
		if err != nil || res.Status >= 300 {
			continue
		}
		var out struct {
			Expiration string `json:"expiration"`
		}
		_ = json.Unmarshal(res.Body, &out)
		_, _ = s.DB.ExecContext(ctx, `INSERT INTO mail_kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v`, key, out.Expiration)
	}
	return nil
}
