package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
)

const (
	// botAccessEvery is how often bots are compared with what their users may run. A change by the admin is
	// applied at once; the loop covers engines that did not answer at that moment.
	botAccessEvery   = 15 * time.Second
	botAccessTimeout = 5 * time.Second
	// engineStartWait covers the start of a new engine.
	engineStartWait = 25 * time.Second
)

// asDeskOwner makes the first active admin the owner. The guest pages, the exchange rate and the desk alerts use
// the engine of the admin. Without an admin nothing is owned.
func (f *Features) asDeskOwner(ctx context.Context) context.Context {
	if f.St == nil {
		return ctx
	}
	var id string
	if err := f.St.DB.QueryRowContext(ctx,
		`SELECT id FROM users WHERE role = $1 AND disabled_at IS NULL ORDER BY created_at, id LIMIT 1`, string(api.Admin)).Scan(&id); err != nil {
		id = ""
	}
	return owner.With(ctx, id)
}

// ownerIsAdmin reports whether the owner in ctx is an active admin. AI is only spent for them.
func (f *Features) ownerIsAdmin(ctx context.Context) bool {
	id := owner.From(ctx)
	if id == "" {
		return false
	}
	u, err := f.St.GetUser(ctx, id)
	return err == nil && u.Role == string(api.Admin) && !u.DisabledAt.Valid
}

// deskEngine forwards to the engine of the desk owner, for work that belongs to no request.
type deskEngine struct{ f *Features }

func (d deskEngine) ForwardJSON(ctx context.Context, method, pathAndQuery string, body any, idempotencyKey string, out any) (int, error) {
	return d.f.Trading.ForwardJSON(d.f.asDeskOwner(ctx), method, pathAndQuery, body, idempotencyKey, out)
}

// engineReady waits for the engine of the owner in ctx, which starts with the first stored account.
func (f *Features) engineReady(ctx context.Context) error {
	if f.Engines == nil {
		return nil
	}
	return f.Engines.WaitReady(ctx, f.Trading.Health, engineStartWait)
}

// stopRevokedBots stops the running bots of a user that the admin took away, or all of them when the user is
// disabled. The engine keeps guarding positions that are already open.
func (f *Features) stopRevokedBots(ctx context.Context, userID string) error {
	u, err := f.St.GetUser(ctx, userID)
	if err != nil || u.Role == string(api.Admin) {
		return err
	}
	var allowed []string
	if !u.DisabledAt.Valid {
		if allowed, err = f.St.ListUserBots(ctx, userID); err != nil {
			return err
		}
	}
	var targets []string
	if f.Engines != nil {
		if acctIDs, aerr := f.Engines.AccountIDs(ctx, userID); aerr == nil && len(acctIDs) > 0 {
			targets = acctIDs
		}
	}
	if len(targets) == 0 {
		targets = []string{""}
	}
	var errs []error
	for _, acctID := range targets {
		baseCtx := owner.With(ctx, userID)
		if acctID != "" {
			baseCtx = owner.WithAccount(baseCtx, acctID)
		}
		actx, cancel := context.WithTimeout(baseCtx, botAccessTimeout)
		var overview struct {
			Items []struct {
				BotID   string `json:"botId"`
				Enabled bool   `json:"enabled"`
			} `json:"items"`
		}
		if _, err := f.Trading.ForwardJSON(actx, http.MethodGet, pythonBotsBase, nil, "", &overview); err != nil {
			cancel()
			errs = append(errs, err)
			continue
		}
		for _, b := range overview.Items {
			if !b.Enabled || auth.BotAllowed(allowed, b.BotID) {
				continue
			}
			var out json.RawMessage
			if _, err := f.Trading.ForwardJSON(actx, http.MethodPost, pythonBotsBase+"/"+b.BotID+"/stop",
				map[string]any{"closeOpenPositions": false}, "", &out); err != nil {
				errs = append(errs, err)
				continue
			}
			meta := map[string]string{"bot": b.BotID}
			if acctID != "" {
				meta["accountId"] = acctID
			}
			f.recordActor(actx, u.Email, "trading.pybots.access_stop", "success", meta)
		}
		cancel()
	}
	return errors.Join(errs...)
}

// stopRevokedBotsNow is stopRevokedBots right after a change by the admin. RunBotAccess retries a failure.
func (f *Features) stopRevokedBotsNow(ctx context.Context, userID string) {
	if f.Engines != nil {
		if ok, err := f.Engines.Has(ctx, userID); err != nil || !ok {
			return
		}
	}
	if err := f.stopRevokedBots(ctx, userID); err != nil {
		f.Log.Warn("bot access not applied yet", "user", userID, "err", err)
	}
}

// RunBotAccess keeps the bots of every user within what the admin allows, until ctx is cancelled.
func (f *Features) RunBotAccess(ctx context.Context) {
	if f.Engines == nil {
		return
	}
	t := time.NewTicker(botAccessEvery)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			owners, err := f.Engines.Owners(ctx)
			if err != nil {
				f.Log.Error("bot access: list engines failed", "err", err)
			}
			sem := make(chan struct{}, 6)
			for _, id := range owners {
				sem <- struct{}{}
				go func(uid string) {
					defer func() { <-sem }()
					if err := f.stopRevokedBots(ctx, uid); err != nil && ctx.Err() == nil {
						f.Log.Debug("bot access check failed", "user", uid, "err", err)
					}
				}(id)
			}
		}
	}
}
