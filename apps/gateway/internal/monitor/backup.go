package monitor

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"sort"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/objstore"
)

// BackupSource describes an expected backup stream (BAK-01). Nyxholm only watches; it never creates backups.
type BackupSource struct {
	ID        string `json:"id"`
	Name      string `json:"name"`
	HostID    string `json:"hostId"`
	Prefix    string `json:"prefix"`
	Schedule  string `json:"schedule"` // daily | hourly
	MinSize   int64  `json:"minSize"`
	Tolerance int    `json:"toleranceMin"`
	Validate  bool   `json:"validate"` // BAK-05
}

// BackupState values (BAK-03).
const (
	BackupOK         = "ok"
	BackupLate       = "late"
	BackupSuspicious = "suspicious"
	BackupFailed     = "failed"
)

// BackupStatus is one source with its latest evaluation.
type BackupStatus struct {
	BackupSource
	Status   string      `json:"status"`
	Reason   string      `json:"reason,omitempty"`
	LastKey  string      `json:"lastKey,omitempty"`
	LastAt   int64       `json:"lastAt,omitempty"`
	LastSize int64       `json:"lastSize"`
	History  []HistPoint `json:"history"`
}

// HistPoint is one backup in the history (BAK-04: sparkline of sizes, last 30).
type HistPoint struct {
	TS   int64 `json:"ts"`
	Size int64 `json:"size"`
}

// Backups evaluates sources against the object store.
type Backups struct {
	DB       *sql.DB
	Store    objstore.Store
	Notifier *Notifier
	Engine   *Engine
	Now      func() time.Time
}

// NewBackups creates the watcher.
func NewBackups(db *sql.DB, st objstore.Store, n *Notifier) *Backups {
	return &Backups{DB: db, Store: st, Notifier: n, Engine: NewEngine(nil), Now: time.Now}
}

// Save creates or updates a source.
func (b *Backups) Save(ctx context.Context, s BackupSource) (BackupSource, error) {
	if s.Name == "" || s.Prefix == "" || len(s.Prefix) > 512 {
		return s, fmt.Errorf("monitor: invalid backup source")
	}
	if s.Schedule != "hourly" {
		s.Schedule = "daily"
	}
	if s.Tolerance <= 0 {
		s.Tolerance = 120
	}
	if s.ID == "" {
		s.ID = uuid.NewString()
	}
	d, _ := json.Marshal(s)
	_, err := b.DB.ExecContext(ctx, `INSERT INTO bak_sources(id,data,created_at) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data`, s.ID, string(d), b.Now().Unix())
	return s, err
}

// Delete removes a source and its history.
func (b *Backups) Delete(ctx context.Context, id string) error {
	for _, q := range []string{`DELETE FROM bak_sources WHERE id=?`, `DELETE FROM bak_history WHERE source_id=?`} {
		if _, err := b.DB.ExecContext(ctx, q, id); err != nil {
			return err
		}
	}
	return nil
}

func (b *Backups) sources(ctx context.Context) ([]BackupSource, error) {
	rows, err := b.DB.QueryContext(ctx, `SELECT data FROM bak_sources ORDER BY created_at`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	var out []BackupSource
	for rows.Next() {
		var d string
		var s BackupSource
		if rows.Scan(&d) == nil && json.Unmarshal([]byte(d), &s) == nil {
			out = append(out, s)
		}
	}
	return out, rows.Err()
}

func validHeader(b []byte) bool {
	return bytes.HasPrefix(b, []byte{0x1f, 0x8b}) || bytes.HasPrefix(b, []byte("PGDMP")) || bytes.HasPrefix(b, []byte{0x28, 0xb5, 0x2f, 0xfd}) || bytes.HasPrefix(b, []byte("BZh"))
}

// Evaluate computes status for one source from the latest objects and the stored history.
func (b *Backups) Evaluate(ctx context.Context, s BackupSource) BackupStatus {
	st := BackupStatus{BackupSource: s, History: []HistPoint{}}
	objs, err := b.Store.List(ctx, s.Prefix)
	if err != nil {
		st.Status, st.Reason = BackupFailed, "listing failed"
		return st
	}
	if len(objs) == 0 {
		st.Status, st.Reason = BackupFailed, "no backup files"
		return st
	}
	sort.Slice(objs, func(i, j int) bool { return objs[i].Modified.After(objs[j].Modified) })
	last := objs[0]
	st.LastKey, st.LastAt, st.LastSize = last.Key, last.Modified.Unix(), last.Size
	_, _ = b.DB.ExecContext(ctx, `INSERT OR IGNORE INTO bak_history(source_id,ts,key,size,status) VALUES(?,?,?,?,?)`, s.ID, last.Modified.Unix(), last.Key, last.Size, "seen")
	rows, err := b.DB.QueryContext(ctx, `SELECT ts,size FROM (SELECT ts,size FROM bak_history WHERE source_id=? ORDER BY ts DESC LIMIT 30) ORDER BY ts`, s.ID)
	if err == nil {
		for rows.Next() {
			var h HistPoint
			if rows.Scan(&h.TS, &h.Size) == nil {
				st.History = append(st.History, h)
			}
		}
		_ = rows.Close()
	}
	every := 24 * time.Hour
	if s.Schedule == "hourly" {
		every = time.Hour
	}
	age := b.Now().Sub(last.Modified)
	st.Status = BackupOK
	switch {
	case age > every+time.Duration(s.Tolerance)*time.Minute:
		st.Status, st.Reason = BackupLate, fmt.Sprintf("last backup is %d hours old", int(age.Hours()))
	case s.MinSize > 0 && last.Size < s.MinSize:
		st.Status, st.Reason = BackupSuspicious, "smaller than the minimum size"
	case len(st.History) >= 2 && st.History[len(st.History)-2].Size > 0 && float64(last.Size) < 0.5*float64(st.History[len(st.History)-2].Size):
		st.Status, st.Reason = BackupSuspicious, "size dropped by more than 50%"
	}
	if st.Status == BackupOK && s.Validate {
		if head, err := b.Store.GetRange(ctx, last.Key, 8); err != nil || !validHeader(head) {
			st.Status, st.Reason = BackupSuspicious, "file header is not a valid dump or archive"
		}
	}
	return st
}

// Check evaluates every source, notifies on changes and returns the statuses.
func (b *Backups) Check(ctx context.Context) ([]BackupStatus, error) {
	srcs, err := b.sources(ctx)
	if err != nil {
		return nil, err
	}
	out := make([]BackupStatus, 0, len(srcs))
	for _, s := range srcs {
		st := b.Evaluate(ctx, s)
		out = append(out, st)
		for _, ev := range b.Engine.Eval(s.ID, []Condition{{Rule: "backup", Active: st.Status != BackupOK, Title: fmt.Sprintf("Backup %s: %s", s.Name, st.Status), Body: st.Reason}}) {
			b.Notifier.Notify(ctx, "backup", ev.Severity, ev.Title, ev.Body, "backup:"+s.ID)
		}
	}
	return out, nil
}

// Run checks every 30 minutes (blueprint §8.4).
func (b *Backups) Run(ctx context.Context, every time.Duration) {
	t := time.NewTicker(every)
	defer t.Stop()
	_, _ = b.Check(ctx)
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			_, _ = b.Check(ctx)
		}
	}
}
