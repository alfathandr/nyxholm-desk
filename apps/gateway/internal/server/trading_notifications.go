package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax"
)

const (
	waSendTimeout = 12 * time.Second
	// notifTestEvery is the pause between two test messages of one user. All users send from one WhatsApp number.
	notifTestEvery = 30 * time.Second
)

// Why a WhatsApp message did not go out. Users read these, so they say nothing about the OpenWA of the admin.
const (
	waNotConnected = "whatsapp_not_connected"
	waRateLimited  = "whatsapp_rate_limited"
	waRefused      = "whatsapp_refused"
	waUnavailable  = "whatsapp_unavailable"
)

type notificationConfigResponse struct {
	Config tradingx.NotificationSettings `json:"config"`
	// Available are the categories this user can get. The daily report is written by the AI Autopilot.
	Available []string `json:"available"`
	// Ready is false until the admin connected OpenWA and chose the session that sends.
	Ready bool `json:"ready"`
}

func (f *Features) waReady(ctx context.Context) bool {
	if f.WA == nil {
		return false
	}
	info, err := f.WA.Info(ctx)
	return err == nil && info.Ready()
}

// sendWhatsApp sends text to one number. The result is "" or one of the reasons above; the cause goes to the log
// with the number masked.
func (f *Features) sendWhatsApp(ctx context.Context, number, text string) string {
	ctx, cancel := context.WithTimeout(ctx, waSendTimeout)
	defer cancel()
	err := f.WA.SendText(ctx, number, text)
	if err == nil {
		return ""
	}
	if f.Log != nil {
		msg := strings.ReplaceAll(err.Error(), number, tradingx.MaskWARecipient(number))
		f.Log.Warn("WhatsApp message not sent", "to", tradingx.MaskWARecipient(number), "err", tradingx.SanitizeFreeText(msg))
	}
	switch {
	case errors.Is(err, wax.ErrNotConnected), errors.Is(err, wax.ErrNoSession):
		return waNotConnected
	case errors.Is(err, wax.ErrRate):
		return waRateLimited
	case errors.Is(err, wax.ErrRefused):
		return waRefused
	}
	return waUnavailable
}

// phoneChanged gives a new account its notifications on the number it signed up with, and lets them follow a changed
// number unless the user had them sent somewhere else.
func (f *Features) phoneChanged(ctx context.Context, userID, old, phone string) error {
	ctx = owner.With(ctx, userID)
	cfg, err := tradingx.LoadNotificationSettings(ctx, f.St.DB)
	if err != nil || (cfg.Number != "" && cfg.Number != old) {
		return err
	}
	if cfg.Number == "" {
		cfg.Enabled = true
	}
	cfg.Number = phone
	cfg.Numbers = []string{phone}
	_, err = tradingx.SaveNotificationSettings(ctx, f.St.DB, cfg)
	return err
}

func (f *Features) notificationConfig(ctx context.Context, cfg tradingx.NotificationSettings) notificationConfigResponse {
	out := notificationConfigResponse{Config: cfg, Available: slices.Clone(tradingx.AllWACategories), Ready: f.waReady(ctx)}
	if !f.ownerIsAdmin(ctx) {
		daily := func(c string) bool { return c == tradingx.CategoryDailyReport }
		out.Available = slices.DeleteFunc(out.Available, daily)
		out.Config.Categories = slices.DeleteFunc(slices.Clone(cfg.Categories), daily)
	}
	return out
}

// resolveNotificationAccountID picks the target Exness account for notification settings:
// explicit ID (must belong to caller), or the caller's active Exness account, or "" if none exist.
func (f *Features) resolveNotificationAccountID(ctx context.Context, requested string) (string, error) {
	requested = strings.TrimSpace(requested)
	if f.ExnessAcct == nil {
		return "", nil
	}
	if requested != "" {
		a, err := f.ExnessAcct.Get(ctx, requested)
		if err != nil {
			return "", err
		}
		return a.ID, nil
	}
	if active, err := f.ExnessAcct.Active(ctx); err == nil {
		return active.ID, nil
	}
	return "", nil
}

// TradingNotificationsHandler serves /v1/trading/notifications/*: per-Exness-account WhatsApp numbers, categories,
// and test messages.
func (f *Features) TradingNotificationsHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx := r.Context()
		internal := func() {
			problem.Write(w, r, http.StatusInternalServerError, "internal", "Internal Server Error")
		}
		switch r.Method + " " + strings.TrimPrefix(r.URL.Path, "/v1/trading/notifications/") {
		case "GET config":
			accountID, err := f.resolveNotificationAccountID(ctx, r.URL.Query().Get("accountId"))
			if err != nil {
				problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Akun Exness tidak ditemukan")
				return
			}
			cfg, err := tradingx.LoadAccountNotificationSettings(ctx, f.St.DB, accountID)
			if err != nil {
				internal()
				return
			}
			writeJSON(w, http.StatusOK, f.notificationConfig(ctx, cfg))

		case "PUT config":
			var in struct {
				AccountID  string   `json:"accountId"`
				Enabled    bool     `json:"enabled"`
				Number     string   `json:"number"`
				Numbers    []string `json:"numbers"`
				Categories []string `json:"categories"`
			}
			dec := json.NewDecoder(io.LimitReader(r.Body, 8<<10))
			dec.DisallowUnknownFields()
			if err := dec.Decode(&in); err != nil {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
				return
			}
			reqAcct := strings.TrimSpace(in.AccountID)
			if reqAcct == "" {
				reqAcct = strings.TrimSpace(r.URL.Query().Get("accountId"))
			}
			accountID, err := f.resolveNotificationAccountID(ctx, reqAcct)
			if err != nil {
				problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Akun Exness tidak ditemukan")
				return
			}
			saved, err := tradingx.SaveAccountNotificationSettings(ctx, f.St.DB, accountID,
				tradingx.NotificationSettings{
					Enabled:    in.Enabled,
					Number:     in.Number,
					Numbers:    in.Numbers,
					Categories: in.Categories,
				})
			if errors.Is(err, tradingx.ErrInvalidNotificationConfig) {
				problem.Write(w, r, http.StatusBadRequest, "invalid_notification_settings", err.Error())
				return
			}
			if err != nil {
				internal()
				return
			}
			auditMeta := map[string]string{
				"enabled":    strconv.FormatBool(saved.Enabled),
				"count":      strconv.Itoa(len(saved.EffectiveNumbers())),
				"categories": strings.Join(saved.Categories, ","),
			}
			if accountID != "" {
				auditMeta["accountId"] = accountID
			}
			f.record(ctx, "trading.notifications.update", "success", auditMeta)
			writeJSON(w, http.StatusOK, f.notificationConfig(ctx, saved))

		case "POST test":
			f.testNotification(w, r)

		default:
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		}
	})
}

// testNotification sends a fixed text to every stored number of the target Exness account.
// Numbers are never taken from the request body.
func (f *Features) testNotification(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	reqAcct := strings.TrimSpace(r.URL.Query().Get("accountId"))
	if r.Body != nil {
		var body struct {
			AccountID string `json:"accountId"`
		}
		if err := json.NewDecoder(io.LimitReader(r.Body, 4<<10)).Decode(&body); err != nil && !errors.Is(err, io.EOF) {
			problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
			return
		}
		if strings.TrimSpace(body.AccountID) != "" {
			reqAcct = strings.TrimSpace(body.AccountID)
		}
	}
	accountID, err := f.resolveNotificationAccountID(ctx, reqAcct)
	if err != nil {
		problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Akun Exness tidak ditemukan")
		return
	}
	cfg, err := tradingx.LoadAccountNotificationSettings(ctx, f.St.DB, accountID)
	numbers := cfg.EffectiveNumbers()
	switch {
	case err != nil:
		problem.Write(w, r, http.StatusInternalServerError, "internal", "Internal Server Error")
		return
	case len(numbers) == 0:
		problem.Write(w, r, http.StatusBadRequest, "notification_number_missing", "No WhatsApp number is stored")
		return
	case !f.waReady(ctx):
		problem.Write(w, r, http.StatusConflict, waNotConnected, "WhatsApp is not connected")
		return
	}
	rateKey := owner.From(ctx)
	if accountID != "" {
		rateKey += ":" + accountID
	}
	if ok, wait := f.deskPipeline().tests.Allow(rateKey); !ok {
		w.Header().Set("Retry-After", strconv.Itoa(int(wait.Seconds())+1))
		problem.Write(w, r, http.StatusTooManyRequests, waRateLimited, "Too many test messages")
		return
	}
	acctLabel := ""
	if accountID != "" && f.ExnessAcct != nil {
		if acct, aerr := f.ExnessAcct.Get(ctx, accountID); aerr == nil && acct.Alias != "" {
			acctLabel = fmt.Sprintf("\nAkun Exness: %s", acct.Alias)
		}
	}
	baseText := fmt.Sprintf("*Pesan uji Nyxholm Desk*%s\nNotifikasi trading akun Anda akan dikirim ke nomor ini.\n%s", acctLabel, tradingx.FormatTSWib(time.Now()))
	text := appendPublicChartLink(baseText, f.GuestChartURL())
	sentCount := 0
	failedCount := 0
	lastReason := ""
	sentTo := make([]string, 0, len(numbers))
	for _, num := range numbers {
		if reason := f.sendWhatsApp(ctx, num, text); reason == "" {
			sentCount++
			sentTo = append(sentTo, tradingx.MaskWARecipient(num))
		} else {
			failedCount++
			if lastReason == "" {
				lastReason = reason
			}
		}
	}
	if sentCount > 0 {
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":          true,
			"sentTo":      sentTo,
			"sentCount":   sentCount,
			"failedCount": failedCount,
		})
		return
	}
	switch lastReason {
	case waRateLimited:
		w.Header().Set("Retry-After", "60")
		problem.Write(w, r, http.StatusTooManyRequests, lastReason, "Too many messages per minute")
	default:
		problem.Write(w, r, http.StatusBadGateway, lastReason, "The message was not sent")
	}
}

// appendPublicChartLink adds the read-only public chart link as the last line of a WhatsApp message.
func appendPublicChartLink(text, link string) string {
	if link == "" || strings.Contains(text, link) {
		return text
	}
	return strings.TrimRight(text, "\n") + "\n\n📈 Chart live: " + link
}
