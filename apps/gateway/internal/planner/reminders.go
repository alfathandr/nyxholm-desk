// Package planner holds the gateway-side Planner jobs: Web Push reminders for calendar events (PLAN-07).
package planner

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/url"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/gapi"
)

// Notifier is the subset of the monitor notifier used here.
type Notifier interface {
	Notify(ctx context.Context, kind, severity, title, body, ref string)
}

// Caller performs allowlisted Google calls.
type Caller interface {
	Do(ctx context.Context, q gapi.Request) (*gapi.Response, error)
}

// Reminders pushes a notification once per event reminder, shortly before the event starts.
type Reminders struct {
	DB  *sql.DB
	API Caller
	N   Notifier
	Now func() time.Time
	// DefaultMinutes applies to events using the calendar's default reminders.
	DefaultMinutes int
}

// New returns a Reminders job.
func New(db *sql.DB, api Caller, n Notifier) *Reminders {
	return &Reminders{DB: db, API: api, N: n, Now: time.Now, DefaultMinutes: 10}
}

type event struct {
	ID       string `json:"id"`
	Summary  string `json:"summary"`
	Location string `json:"location"`
	Status   string `json:"status"`
	Start    struct {
		DateTime string `json:"dateTime"`
	} `json:"start"`
	Reminders struct {
		UseDefault bool `json:"useDefault"`
		Overrides  []struct {
			Method  string `json:"method"`
			Minutes int    `json:"minutes"`
		} `json:"overrides"`
	} `json:"reminders"`
}

// Tick looks 25 hours ahead and sends reminders whose time has come. It is idempotent: a reminder fires at most once.
func (r *Reminders) Tick(ctx context.Context) (int, error) {
	now := r.Now()
	q := url.Values{"singleEvents": {"true"}, "orderBy": {"startTime"}, "timeMin": {now.Add(-time.Hour).UTC().Format(time.RFC3339)}, "timeMax": {now.Add(25 * time.Hour).UTC().Format(time.RFC3339)}, "maxResults": {"100"}}
	resp, err := r.API.Do(ctx, gapi.Request{Account: "primary", Product: gapi.Calendar, Method: "GET", Path: "/calendars/primary/events", RawQuery: q.Encode()})
	if err != nil {
		return 0, err
	}
	if resp.Status != 200 {
		return 0, fmt.Errorf("planner: calendar answered %d", resp.Status)
	}
	var list struct {
		Items []event `json:"items"`
	}
	if err := json.Unmarshal(resp.Body, &list); err != nil {
		return 0, err
	}
	sent := 0
	for _, e := range list.Items {
		if e.Status == "cancelled" || e.Start.DateTime == "" {
			continue // all-day events have no clock time to remind about
		}
		start, err := time.Parse(time.RFC3339, e.Start.DateTime)
		if err != nil {
			continue
		}
		mins := []int{}
		if e.Reminders.UseDefault {
			mins = append(mins, r.DefaultMinutes)
		}
		for _, o := range e.Reminders.Overrides {
			if o.Method == "popup" || o.Method == "email" {
				mins = append(mins, o.Minutes)
			}
		}
		for _, m := range mins {
			fire := start.Add(-time.Duration(m) * time.Minute)
			if fire.After(now) || now.Sub(fire) > 30*time.Minute || !start.After(now.Add(-10*time.Minute)) {
				continue
			}
			key := fmt.Sprintf("%s|%s|%d", e.ID, e.Start.DateTime, m)
			res, err := r.DB.ExecContext(ctx, `INSERT OR IGNORE INTO planner_notified(k,at) VALUES(?,?)`, key, now.Unix())
			if err != nil {
				return sent, err
			}
			if n, _ := res.RowsAffected(); n == 0 {
				continue
			}
			title := e.Summary
			if title == "" {
				title = "Event"
			}
			body := start.In(time.FixedZone("WIB", 7*3600)).Format("15:04") + " WIB"
			if e.Location != "" {
				body += " · " + e.Location
			}
			r.N.Notify(ctx, "planner.reminder", "info", title, body, "/planner")
			sent++
		}
	}
	_, _ = r.DB.ExecContext(ctx, `DELETE FROM planner_notified WHERE at < ?`, now.AddDate(0, 0, -3).Unix())
	return sent, nil
}

// Run ticks every minute until ctx ends. Errors (not linked, offline) are expected and ignored.
func (r *Reminders) Run(ctx context.Context) {
	t := time.NewTicker(time.Minute)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			_, _ = r.Tick(ctx)
		}
	}
}
