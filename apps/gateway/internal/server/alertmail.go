package server

import (
	"context"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/gapi"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/integrations"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/monitor"
)

// alertMailer sends alert emails to the owner through one of the connected Gmail accounts (MON-07). A mail with the same subject is
// not repeated within the daily cooldown (24 hours), persisted in SQLite so gateway restarts do not re-send alerts.
type alertMailer struct {
	db       *sql.DB
	ints     *integrations.Service
	gapi     *gapi.Service
	to       string
	cooldown time.Duration
	now      func() time.Time

	mu     sync.Mutex
	loaded bool
	last   map[string]time.Time
}

func newAlertMailer(ints *integrations.Service, g *gapi.Service, to string) *alertMailer {
	return &alertMailer{ints: ints, gapi: g, to: to, cooldown: monitor.Cooldown, now: time.Now, last: map[string]time.Time{}}
}

var errNoMailAccount = errors.New("alertmail: no connected gmail account")

func header(s string) string { return strings.NewReplacer("\r", " ", "\n", " ", "\x00", "").Replace(s) }

func (m *alertMailer) loadLocked(ctx context.Context, now time.Time) {
	if m.loaded || m.db == nil {
		return
	}
	m.loaded = true
	var b []byte
	if err := m.db.QueryRowContext(ctx, `SELECT blob FROM mon_kv WHERE name='alertmail_last'`).Scan(&b); err != nil {
		return
	}
	var saved map[string]int64
	if json.Unmarshal(b, &saved) != nil {
		return
	}
	for k, ts := range saved {
		t := time.Unix(ts, 0)
		if now.Sub(t) < m.cooldown {
			if cur, ok := m.last[k]; !ok || t.After(cur) {
				m.last[k] = t
			}
		}
	}
}

func (m *alertMailer) saveLocked(ctx context.Context, now time.Time) {
	if m.db == nil {
		return
	}
	saved := make(map[string]int64, len(m.last))
	for k, t := range m.last {
		if now.Sub(t) < m.cooldown {
			saved[k] = t.Unix()
		} else {
			delete(m.last, k)
		}
	}
	b, err := json.Marshal(saved)
	if err != nil {
		return
	}
	_, _ = m.db.ExecContext(ctx, `INSERT INTO mon_kv(name, blob) VALUES('alertmail_last', ?) ON CONFLICT(name) DO UPDATE SET blob=excluded.blob`, b)
}

// Send implements monitor.EmailSender.
func (m *alertMailer) Send(ctx context.Context, subject, body string) error {
	subject = header(subject)
	now := m.now()
	m.mu.Lock()
	m.loadLocked(ctx, now)
	prev, hadPrev := m.last[subject]
	if hadPrev && now.Sub(prev) < m.cooldown {
		m.mu.Unlock()
		return nil
	}
	m.last[subject] = now
	m.mu.Unlock()

	rollback := func() {
		m.mu.Lock()
		if hadPrev {
			m.last[subject] = prev
		} else {
			delete(m.last, subject)
		}
		m.mu.Unlock()
	}

	recs, err := m.ints.List(ctx)
	if err != nil {
		rollback()
		return err
	}
	var pick, from string
	for _, r := range recs {
		if r.Provider != integrations.ProviderGmail || r.Status != integrations.StatusOK {
			continue
		}
		if pick == "" || strings.EqualFold(r.Account, m.to) {
			pick, from = r.ID, r.Account
		}
	}
	if pick == "" {
		rollback()
		return errNoMailAccount
	}
	raw := fmt.Sprintf("From: %s\r\nTo: %s\r\nSubject: [Nyxholm] %s\r\nContent-Type: text/plain; charset=utf-8\r\nMIME-Version: 1.0\r\n\r\n%s\r\n", header(from), header(m.to), subject, strings.ReplaceAll(body, "\r\n", "\n"))
	payload, _ := json.Marshal(map[string]string{"raw": base64.RawURLEncoding.EncodeToString([]byte(raw))})
	res, err := m.gapi.Do(ctx, gapi.Request{Account: pick, Product: gapi.Gmail, Method: "POST", Path: "/users/me/messages/send", Body: payload, ContentType: "application/json"})
	if err != nil {
		rollback()
		return err
	}
	if res.Status >= 300 {
		rollback()
		return fmt.Errorf("alertmail: gmail returned %d", res.Status)
	}
	m.mu.Lock()
	m.saveLocked(ctx, now)
	m.mu.Unlock()
	return nil
}
