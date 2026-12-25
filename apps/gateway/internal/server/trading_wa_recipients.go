package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

// waRecipientView is the API shape: the number is always masked.
type waRecipientView struct {
	ID           string   `json:"id"`
	Label        string   `json:"label"`
	NumberMasked string   `json:"numberMasked"`
	Enabled      bool     `json:"enabled"`
	AccountScope string   `json:"accountScope"`
	AccountIDs   []string `json:"accountIds"`
	Categories   []string `json:"categories"`
	CreatedAt    int64    `json:"createdAt"`
	UpdatedAt    int64    `json:"updatedAt"`
}

func toWARecipientView(r tradingx.WARecipient) waRecipientView {
	return waRecipientView{
		ID: r.ID, Label: r.Label, NumberMasked: tradingx.MaskWARecipient(r.Number), Enabled: r.Enabled,
		AccountScope: r.AccountScope, AccountIDs: r.AccountIDs, Categories: r.Categories,
		CreatedAt: r.CreatedAt, UpdatedAt: r.UpdatedAt,
	}
}

func (f *Features) handleWARecipients(ctx context.Context, w http.ResponseWriter, r *http.Request, sub string) {
	parts := []string{}
	if sub != "" {
		parts = strings.Split(sub, "/")
	}
	db := f.St.DB
	fail := func(err error) {
		switch {
		case errors.Is(err, tradingx.ErrRecipientNotFound):
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Penerima tidak ditemukan")
		case errors.Is(err, tradingx.ErrInvalidNotificationConfig):
			problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, err.Error())
		default:
			problem.Write(w, r, http.StatusInternalServerError, "internal", "Gagal memproses penerima WhatsApp")
		}
	}
	readInput := func() (tradingx.WARecipientInput, bool) {
		var in tradingx.WARecipientInput
		dec := json.NewDecoder(io.LimitReader(r.Body, 32<<10))
		dec.DisallowUnknownFields()
		if err := dec.Decode(&in); err != nil {
			problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
			return in, false
		}
		if err := f.checkRecipientAccounts(ctx, in); err != nil {
			fail(err)
			return in, false
		}
		return in, true
	}
	audit := func(action string, rec tradingx.WARecipient) {
		f.record(ctx, action, "success", map[string]string{"id": rec.ID, "label": rec.Label})
	}

	switch {
	case len(parts) == 0 && r.Method == http.MethodGet:
		list, err := tradingx.ListWARecipients(ctx, db)
		if err != nil {
			fail(err)
			return
		}
		views := make([]waRecipientView, 0, len(list))
		for _, rc := range list {
			views = append(views, toWARecipientView(rc))
		}
		writeJSON(w, http.StatusOK, map[string]any{"recipients": views, "max": 25})

	case len(parts) == 0 && r.Method == http.MethodPost:
		in, ok := readInput()
		if !ok {
			return
		}
		rec, err := tradingx.CreateWARecipient(ctx, db, in)
		if err != nil {
			fail(err)
			return
		}
		audit("trading.notifications.recipient.create", rec)
		writeJSON(w, http.StatusCreated, toWARecipientView(rec))

	case len(parts) == 1 && r.Method == http.MethodPut:
		in, ok := readInput()
		if !ok {
			return
		}
		rec, err := tradingx.UpdateWARecipient(ctx, db, parts[0], in)
		if err != nil {
			fail(err)
			return
		}
		audit("trading.notifications.recipient.update", rec)
		writeJSON(w, http.StatusOK, toWARecipientView(rec))

	case len(parts) == 1 && r.Method == http.MethodDelete:
		cur, err := tradingx.GetWARecipient(ctx, db, parts[0])
		if err == nil {
			err = tradingx.DeleteWARecipient(ctx, db, parts[0])
		}
		if err != nil {
			fail(err)
			return
		}
		audit("trading.notifications.recipient.delete", cur)
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})

	case len(parts) == 2 && parts[1] == "enabled" && r.Method == http.MethodPost:
		var body struct {
			Enabled *bool `json:"enabled"`
		}
		if err := json.NewDecoder(io.LimitReader(r.Body, 4<<10)).Decode(&body); err != nil || body.Enabled == nil {
			problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "enabled (boolean) wajib diisi")
			return
		}
		rec, err := tradingx.SetWARecipientEnabled(ctx, db, parts[0], *body.Enabled)
		if err != nil {
			fail(err)
			return
		}
		audit("trading.notifications.recipient.enabled", rec)
		writeJSON(w, http.StatusOK, toWARecipientView(rec))

	case len(parts) == 2 && parts[1] == "test" && r.Method == http.MethodPost:
		f.testWARecipient(ctx, w, r, parts[0], fail)

	default:
		problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
	}
}

// checkRecipientAccounts verifies selected account ids exist in the Exness registry.
func (f *Features) checkRecipientAccounts(ctx context.Context, in tradingx.WARecipientInput) error {
	if in.AccountScope != tradingx.ScopeSelected || f.ExnessAcct == nil {
		return nil
	}
	for _, id := range in.AccountIDs {
		if strings.TrimSpace(id) == "" {
			continue
		}
		if _, err := f.ExnessAcct.Get(ctx, id); err != nil {
			return fmt.Errorf("%w: akun Exness %q tidak ditemukan", tradingx.ErrInvalidNotificationConfig, id)
		}
	}
	return nil
}

var waCategoryLabels = map[string]string{
	tradingx.CategoryExecution:     "Eksekusi Open/Close",
	tradingx.CategoryRatchet:       "Update SL+/Ratchet",
	tradingx.CategoryAuditCooldown: "Audit Loss & Cooldown",
	tradingx.CategorySystemHealth:  "Kendala & Kesehatan Sistem",
	tradingx.CategoryDailyReport:   "Laporan & Jurnal Harian",
}

func (f *Features) testWARecipient(ctx context.Context, w http.ResponseWriter, r *http.Request, id string, fail func(error)) {
	rec, err := tradingx.GetWARecipient(ctx, f.St.DB, id)
	if err != nil {
		fail(err)
		return
	}
	cfg, err := tradingx.LoadWANotificationConfig(ctx, f.St.DB)
	if err != nil {
		fail(err)
		return
	}
	if strings.TrimSpace(cfg.WASession) == "" {
		problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Pilih sesi WhatsApp terlebih dahulu")
		return
	}
	if f.WA == nil {
		problem.Write(w, r, http.StatusConflict, "whatsapp_not_connected", "WhatsApp (OpenWA) is not connected")
		return
	}
	if info, ierr := f.WA.Info(ctx); ierr != nil || !info.Connected {
		problem.Write(w, r, http.StatusConflict, "whatsapp_not_connected", "WhatsApp (OpenWA) is not connected")
		return
	}
	scope := "Semua Akun"
	if rec.AccountScope == tradingx.ScopeSelected {
		names := make([]string, 0, len(rec.AccountIDs))
		for _, aid := range rec.AccountIDs {
			name := aid
			if f.ExnessAcct != nil {
				if a, aerr := f.ExnessAcct.Get(ctx, aid); aerr == nil && a.Alias != "" {
					name = a.Alias
				}
			}
			names = append(names, name)
		}
		scope = strings.Join(names, ", ")
	}
	cats := make([]string, 0, len(rec.Categories))
	for _, c := range rec.Categories {
		cats = append(cats, waCategoryLabels[c])
	}
	if len(cats) == 0 {
		cats = append(cats, "Belum ada jenis laporan")
	}
	msg := fmt.Sprintf("🔔 *Tes Notifikasi Nyxholm*\n• Penerima: *%s*\n• Scope akun: %s\n• Jenis laporan: %s\n• Waktu: %s",
		rec.Label, scope, strings.Join(cats, ", "), time.Now().Format("02 Jan 2006 15:04 MST"))
	res := f.dispatchTradingWATo(ctx, cfg.WASession, []string{rec.Number}, msg)
	writeJSON(w, http.StatusOK, res)
}

func (f *Features) handleWAPreview(w http.ResponseWriter, r *http.Request) {
	category := strings.TrimSpace(r.URL.Query().Get("category"))
	ev, ok := tradingx.SampleNotificationEvent(category)
	if !ok {
		problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "category tidak dikenal")
		return
	}
	text := tradingx.FormatTradeNotificationMessageFX(ev, f.TradingFX)
	writeJSON(w, http.StatusOK, map[string]any{"category": category, "label": waCategoryLabels[category], "text": text})
}
