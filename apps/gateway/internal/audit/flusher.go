package audit

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/drive"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/objstore"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

// wib is the owner's time zone for monthly log files (fixed offset: no tzdata in the image).
var wib = time.FixedZone("WIB", 7*3600)

// Line is one JSON line of the monthly audit file (`audit/YYYY-MM.jsonl`).
type Line struct {
	ID      string            `json:"id"`
	At      time.Time         `json:"at"`
	Action  string            `json:"action"`
	Outcome string            `json:"outcome"`
	Actor   string            `json:"actor,omitempty"`
	IP      string            `json:"ip,omitempty"`
	Detail  map[string]string `json:"detail,omitempty"`
}

// Sink receives audit lines for a month. Append must be idempotent by line id, because a flush that
// succeeded on one sink and failed on another is retried in full.
type Sink interface {
	Name() string
	Append(ctx context.Context, month string, lines []Line) error
}

// encodeNew returns existing (a JSONL file) plus every line whose id is not yet present.
func encodeNew(existing []byte, lines []Line) ([]byte, int, error) {
	seen := map[string]bool{}
	for _, raw := range bytes.Split(existing, []byte("\n")) {
		if len(bytes.TrimSpace(raw)) == 0 {
			continue
		}
		var l struct {
			ID string `json:"id"`
		}
		if err := json.Unmarshal(raw, &l); err == nil {
			seen[l.ID] = true
		}
	}
	out := bytes.Clone(existing)
	if len(out) > 0 && out[len(out)-1] != '\n' {
		out = append(out, '\n')
	}
	added := 0
	for _, l := range lines {
		if seen[l.ID] {
			continue
		}
		b, err := json.Marshal(l)
		if err != nil {
			return nil, 0, err
		}
		out = append(append(out, b...), '\n')
		added++
	}
	return out, added, nil
}

// DriveSink appends to `audit/YYYY-MM.jsonl` in the owner's appDataFolder.
type DriveSink struct {
	Client func(ctx context.Context) (drive.Client, error)
}

func (DriveSink) Name() string { return "drive" }

func (d DriveSink) Append(ctx context.Context, month string, lines []Line) error {
	c, err := d.Client(ctx)
	if err != nil {
		return err
	}
	name := "audit/" + month + ".jsonl"
	f, err := c.FindNamed(ctx, name)
	var existing []byte
	switch {
	case errors.Is(err, drive.ErrNotFound):
	case err != nil:
		return err
	default:
		if existing, err = c.Download(ctx, f.ID); err != nil {
			return err
		}
	}
	out, added, err := encodeNew(existing, lines)
	if err != nil || added == 0 {
		return err
	}
	if f == nil {
		_, err = c.CreateNamed(ctx, name, out)
		return err
	}
	_, err = c.Update(ctx, f.ID, out)
	return err
}

// R2Sink appends to `audit/YYYY-MM.jsonl` in the backup bucket.
type R2Sink struct{ Store objstore.Store }

func (R2Sink) Name() string { return "r2" }

func (r R2Sink) Append(ctx context.Context, month string, lines []Line) error {
	key := "audit/" + month + ".jsonl"
	existing, err := r.Store.Get(ctx, key)
	if err != nil && !errors.Is(err, objstore.ErrNotFound) {
		return err
	}
	out, added, err := encodeNew(existing, lines)
	if err != nil || added == 0 {
		return err
	}
	return r.Store.Put(ctx, key, out)
}

// Flusher copies unflushed audit rows to the sinks every few minutes (blueprint §3.1, §8.4).
type Flusher struct {
	st    *store.Store
	sinks []Sink
	log   *slog.Logger
	now   func() time.Time
	batch int64
}

// NewFlusher returns a Flusher. With no sinks, Flush is a no-op that leaves rows queued.
func NewFlusher(st *store.Store, log *slog.Logger, sinks ...Sink) *Flusher {
	return &Flusher{st: st, sinks: sinks, log: log, now: time.Now, batch: 500}
}

// Flush sends pending rows to every sink; rows are marked flushed only if ALL sinks accepted their month.
func (f *Flusher) Flush(ctx context.Context) (int, error) {
	if len(f.sinks) == 0 {
		return 0, nil
	}
	rows, err := f.st.ListUnflushedAudit(ctx, f.batch)
	if err != nil || len(rows) == 0 {
		return 0, err
	}
	byMonth := map[string][]db.Audit{}
	for _, r := range rows {
		m := time.Unix(r.At, 0).In(wib).Format("2006-01")
		byMonth[m] = append(byMonth[m], r)
	}
	flushed := 0
	var firstErr error
	for month, rs := range byMonth {
		lines := make([]Line, 0, len(rs))
		for _, r := range rs {
			l := Line{ID: r.ID, At: time.Unix(r.At, 0).UTC(), Action: r.Action, Outcome: r.Outcome, Actor: r.Actor, IP: r.Ip}
			_ = json.Unmarshal([]byte(r.Detail), &l.Detail)
			lines = append(lines, l)
		}
		ok := true
		for _, s := range f.sinks {
			if err := s.Append(ctx, month, lines); err != nil {
				ok = false
				if firstErr == nil {
					firstErr = fmt.Errorf("audit sink %s: %w", s.Name(), err)
				}
				f.log.Warn("audit flush failed", "sink", s.Name(), "month", month, "err", err)
			}
		}
		if !ok {
			continue
		}
		for _, r := range rs {
			if err := f.st.MarkAuditFlushed(ctx, r.ID); err != nil {
				return flushed, err
			}
			flushed++
		}
	}
	return flushed, firstErr
}

// Pending returns the number of unflushed rows and the age of the oldest (System status).
func (f *Flusher) Pending(ctx context.Context) (int, time.Duration, error) {
	rows, err := f.st.ListUnflushedAudit(ctx, 1000)
	if err != nil || len(rows) == 0 {
		return 0, 0, err
	}
	return len(rows), f.now().Sub(time.Unix(rows[0].At, 0)), nil
}

// Run flushes every interval until ctx is cancelled.
func (f *Flusher) Run(ctx context.Context, every time.Duration) {
	t := time.NewTicker(every)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			if _, err := f.Flush(ctx); err != nil {
				f.log.Debug("audit flush error", "err", err)
			}
		}
	}
}
