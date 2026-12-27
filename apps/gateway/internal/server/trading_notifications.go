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

// TradingNotificationsHandler serves /v1/trading/notifications/*: the caller's own number, what is sent to it, and a
// test message to that number.
func (f *Features) TradingNotificationsHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx := r.Context()
		internal := func() {
			problem.Write(w, r, http.StatusInternalServerError, "internal", "Internal Server Error")
		}
		switch r.Method + " " + strings.TrimPrefix(r.URL.Path, "/v1/trading/notifications/") {
		case "GET config":
			cfg, err := tradingx.LoadNotificationSettings(ctx, f.St.DB)
			if err != nil {
				internal()
				return
			}
			writeJSON(w, http.StatusOK, f.notificationConfig(ctx, cfg))

		case "PUT config":
			var in struct {
				Enabled    bool     `json:"enabled"`
				Number     string   `json:"number"`
				Categories []string `json:"categories"`
			}
			dec := json.NewDecoder(io.LimitReader(r.Body, 4<<10))
			dec.DisallowUnknownFields()
			if err := dec.Decode(&in); err != nil {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
				return
			}
			saved, err := tradingx.SaveNotificationSettings(ctx, f.St.DB,
				tradingx.NotificationSettings{Enabled: in.Enabled, Number: in.Number, Categories: in.Categories})
			if errors.Is(err, tradingx.ErrInvalidNotificationConfig) {
				problem.Write(w, r, http.StatusBadRequest, "invalid_notification_settings", err.Error())
				return
			}
			if err != nil {
				internal()
				return
			}
			f.record(ctx, "trading.notifications.update", "success", map[string]string{
				"enabled": strconv.FormatBool(saved.Enabled), "categories": strings.Join(saved.Categories, ","),
			})
			writeJSON(w, http.StatusOK, f.notificationConfig(ctx, saved))

		case "POST test":
			f.testNotification(w, r)

		default:
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		}
	})
}

// testNotification sends a fixed text to the stored number of the caller. The number is never taken from the request.
func (f *Features) testNotification(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	cfg, err := tradingx.LoadNotificationSettings(ctx, f.St.DB)
	switch {
	case err != nil:
		problem.Write(w, r, http.StatusInternalServerError, "internal", "Internal Server Error")
		return
	case cfg.Number == "":
		problem.Write(w, r, http.StatusBadRequest, "notification_number_missing", "No WhatsApp number is stored")
		return
	case !f.waReady(ctx):
		problem.Write(w, r, http.StatusConflict, waNotConnected, "WhatsApp is not connected")
		return
	}
	if ok, wait := f.deskPipeline().tests.Allow(owner.From(ctx)); !ok {
		w.Header().Set("Retry-After", strconv.Itoa(int(wait.Seconds())+1))
		problem.Write(w, r, http.StatusTooManyRequests, waRateLimited, "Too many test messages")
		return
	}
	text := fmt.Sprintf("*Pesan uji Nyxholm Desk*\nNotifikasi trading akun Anda akan dikirim ke nomor ini.\n%s", tradingx.FormatTSWib(time.Now()))
	switch reason := f.sendWhatsApp(ctx, cfg.Number, text); reason {
	case "":
		writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
	case waRateLimited:
		w.Header().Set("Retry-After", "60")
		problem.Write(w, r, http.StatusTooManyRequests, reason, "Too many messages per minute")
	default:
		problem.Write(w, r, http.StatusBadGateway, reason, "The message was not sent")
	}
}

// appendPublicChartLink adds the read-only public chart link as the last line of a WhatsApp message.
func appendPublicChartLink(text, link string) string {
	if link == "" || strings.Contains(text, link) {
		return text
	}
	return strings.TrimRight(text, "\n") + "\n\n📈 Chart live: " + link
}
