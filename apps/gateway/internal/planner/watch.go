package planner

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"strconv"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/gapi"
)

// Publisher pushes a realtime hint to the open app.
type Publisher interface {
	Publish(typ string, data json.RawMessage)
}

// Watch keeps one Google Calendar push channel for the primary calendar and turns its notifications into realtime hints.
// Polling in the browser stays as the fallback; a lost channel only costs latency.
type Watch struct {
	DB      *sql.DB
	API     Caller
	Hub     Publisher
	Address func() string // public https URL of /hooks/calendar
	Now     func() time.Time
}

// NewWatch returns a Watch.
func NewWatch(db *sql.DB, api Caller, hub Publisher, address func() string) *Watch {
	return &Watch{DB: db, API: api, Hub: hub, Address: address, Now: time.Now}
}

func hashToken(t string) string { h := sha256.Sum256([]byte(t)); return hex.EncodeToString(h[:]) }

// Ensure registers a channel when none exists or the current one expires within a day, and stops the old one.
func (w *Watch) Ensure(ctx context.Context) error {
	var oldID, oldRes string
	var exp int64
	err := w.DB.QueryRowContext(ctx, `SELECT channel_id,resource_id,expires_at FROM cal_watch WHERE id='main'`).Scan(&oldID, &oldRes, &exp)
	if err == nil && time.Unix(exp, 0).After(w.Now().Add(24*time.Hour)) {
		return nil
	}
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return err
	}
	raw := make([]byte, 24)
	if _, err := rand.Read(raw); err != nil {
		return err
	}
	token, id := hex.EncodeToString(raw), uuid.NewString()
	body, _ := json.Marshal(map[string]any{"id": id, "type": "web_hook", "address": w.Address(), "token": token})
	res, err := w.API.Do(ctx, gapi.Request{Account: "primary", Product: gapi.Calendar, Method: "POST", Path: "/calendars/primary/events/watch", Body: body, ContentType: "application/json"})
	if err != nil {
		return err
	}
	if res.Status >= 300 {
		return errors.New("planner: calendar watch refused")
	}
	var out struct {
		ResourceID string `json:"resourceId"`
		Expiration string `json:"expiration"` // milliseconds since the epoch, as a string
	}
	_ = json.Unmarshal(res.Body, &out)
	ms, _ := strconv.ParseInt(out.Expiration, 10, 64)
	expires := w.Now().Add(6 * 24 * time.Hour).Unix()
	if ms > 0 {
		expires = ms / 1000
	}
	if _, err := w.DB.ExecContext(ctx, `INSERT INTO cal_watch(id,channel_id,token_hash,resource_id,expires_at) VALUES('main',?,?,?,?)
		ON CONFLICT(id) DO UPDATE SET channel_id=excluded.channel_id, token_hash=excluded.token_hash, resource_id=excluded.resource_id, expires_at=excluded.expires_at`, id, hashToken(token), out.ResourceID, expires); err != nil {
		return err
	}
	if oldID != "" { // best effort: the old channel would only produce duplicate hints
		stop, _ := json.Marshal(map[string]string{"id": oldID, "resourceId": oldRes})
		_, _ = w.API.Do(ctx, gapi.Request{Account: "primary", Product: gapi.Calendar, Method: "POST", Path: "/channels/stop", Body: stop, ContentType: "application/json"})
	}
	return nil
}

// Accept verifies a notification (channel id + token) and, for a real change, tells the browser. "sync" is Google's first ping.
func (w *Watch) Accept(ctx context.Context, channelID, token, state string) bool {
	var id, hash string
	if w.DB.QueryRowContext(ctx, `SELECT channel_id,token_hash FROM cal_watch WHERE id='main'`).Scan(&id, &hash) != nil {
		return false
	}
	if subtle.ConstantTimeCompare([]byte(id), []byte(channelID)) != 1 || subtle.ConstantTimeCompare([]byte(hash), []byte(hashToken(token))) != 1 {
		return false
	}
	if state != "sync" && w.Hub != nil {
		w.Hub.Publish("cal", json.RawMessage(`{"changed":true}`))
	}
	return true
}

// Run renews the channel every few hours until ctx ends (errors such as "Planner not connected" are expected).
func (w *Watch) Run(ctx context.Context) {
	_ = w.Ensure(ctx)
	t := time.NewTicker(6 * time.Hour)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			_ = w.Ensure(ctx)
		}
	}
}
