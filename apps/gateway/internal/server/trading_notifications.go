package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax"
)

type tradingWASessionSummary struct {
	ID        string `json:"id"`
	Name      string `json:"name"`
	Phone     string `json:"phone,omitempty"`
	Status    string `json:"status"` // "connected" | "connecting" | "qr" | "stopped" | "disconnected"
	RawStatus string `json:"rawStatus,omitempty"`
}

type tradingNotificationConfigResponse struct {
	Config         tradingx.WANotificationConfig `json:"config"`
	RecipientCount int                           `json:"recipientCount"`
	WAConnected    bool                          `json:"waConnected"`
	Sessions       []tradingWASessionSummary     `json:"sessions"`
}

type tradingNotificationDeliveryResult struct {
	Recipient string `json:"recipient"`
	OK        bool   `json:"ok"`
	Error     string `json:"error,omitempty"`
}

type tradingNotificationTestResponse struct {
	OK          bool                                `json:"ok"`
	SentCount   int                                 `json:"sentCount"`
	FailedCount int                                 `json:"failedCount"`
	Results     []tradingNotificationDeliveryResult `json:"results"`
	Detail      string                              `json:"detail"`
}

func normalizeOpenWASessionStatus(raw string) string {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "ready", "connected", "authenticated", "working", "open", "online":
		return "connected"
	case "qr", "qr_ready", "scan_qr", "scan_qr_code", "pairing", "awaiting_qr", "unpaired":
		return "qr"
	case "stopped", "stop", "idle", "created":
		return "stopped"
	case "starting", "connecting", "initializing", "authenticating", "loading", "reconnecting", "opening":
		return "connecting"
	default:
		return "disconnected"
	}
}

func parseOpenWASessions(body []byte) []tradingWASessionSummary {
	var rawList []map[string]any
	if err := json.Unmarshal(body, &rawList); err != nil {
		var wrapped map[string]json.RawMessage
		if json.Unmarshal(body, &wrapped) == nil {
			for _, key := range []string{"data", "items", "sessions", "results"} {
				if v, ok := wrapped[key]; ok && json.Unmarshal(v, &rawList) == nil {
					break
				}
			}
		}
	}
	strVal := func(m map[string]any, keys ...string) string {
		for _, k := range keys {
			if v, ok := m[k]; ok {
				switch t := v.(type) {
				case string:
					if s := strings.TrimSpace(t); s != "" {
						return s
					}
				case float64:
					return fmt.Sprintf("%.0f", t)
				}
			}
		}
		return ""
	}
	out := make([]tradingWASessionSummary, 0, len(rawList))
	for _, r := range rawList {
		id := strVal(r, "id", "sessionId", "name")
		if id == "" {
			continue
		}
		name := strVal(r, "name")
		if name == "" {
			name = id
		}
		phone := strVal(r, "phone", "number")
		if phone == "" {
			if me, ok := r["me"].(map[string]any); ok {
				phone = strVal(me, "user", "phone", "id")
			}
		}
		rawStatus := strVal(r, "status", "state")
		out = append(out, tradingWASessionSummary{
			ID:        id,
			Name:      name,
			Phone:     phone,
			Status:    normalizeOpenWASessionStatus(rawStatus),
			RawStatus: rawStatus,
		})
	}
	return out
}

func (f *Features) listOpenWASessions(ctx context.Context) (bool, []tradingWASessionSummary) {
	if f.WA == nil {
		return false, []tradingWASessionSummary{}
	}
	info, err := f.WA.Info(ctx)
	if err != nil || !info.Connected {
		return false, []tradingWASessionSummary{}
	}
	callCtx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	code, body, _, err := f.WA.Proxy(callCtx, http.MethodGet, "/api/sessions", "", nil, "")
	if err != nil || code != http.StatusOK {
		return true, []tradingWASessionSummary{}
	}
	return true, parseOpenWASessions(body)
}

func (f *Features) sendOpenWAText(ctx context.Context, session, recipient, text string) error {
	if f.WA == nil {
		return wax.ErrNotConnected
	}
	chatID := tradingx.RecipientToChatID(recipient)
	payload, err := json.Marshal(map[string]any{
		"chatId": chatID,
		"type":   "text",
		"text":   text,
	})
	if err != nil {
		return err
	}
	escaped := url.PathEscape(session)
	path := "/api/sessions/" + escaped + "/messages"
	code, out, _, err := f.WA.Proxy(ctx, http.MethodPost, path, "", payload, "application/json")
	if err != nil {
		return err
	}
	if code == http.StatusNotFound || code == http.StatusMethodNotAllowed {
		fallbackBody, _ := json.Marshal(map[string]any{
			"chatId": chatID,
			"text":   text,
		})
		code, out, _, err = f.WA.Proxy(ctx, http.MethodPost, path+"/send-text", "", fallbackBody, "application/json")
		if err != nil {
			return err
		}
	}
	if code >= 300 {
		msg := strings.TrimSpace(string(out))
		if len(msg) > 160 {
			msg = msg[:160]
		}
		if msg == "" {
			msg = fmt.Sprintf("HTTP %d", code)
		}
		return fmt.Errorf("OpenWA rejected send (%d): %s", code, msg)
	}
	return nil
}

func (f *Features) dispatchTradingWANotification(ctx context.Context, cfg tradingx.WANotificationConfig, text string) tradingNotificationTestResponse {
	return f.dispatchTradingWATo(ctx, cfg.WASession, cfg.Recipients, text)
}

// dispatchTradingWATo sends text to each normalized recipient; results carry masked numbers only.
func (f *Features) dispatchTradingWATo(ctx context.Context, session string, recipients []string, text string) tradingNotificationTestResponse {
	cfg := tradingx.WANotificationConfig{WASession: session, Recipients: recipients}
	res := tradingNotificationDeliveryResultsInit(len(recipients))
	text = appendPublicChartLink(text, f.PublicTradingChartURL())
	for _, recipient := range cfg.Recipients {
		sendCtx, cancel := context.WithTimeout(ctx, 12*time.Second)
		err := f.sendOpenWAText(sendCtx, cfg.WASession, recipient, text)
		cancel()
		if err != nil {
			res.FailedCount++
			res.Results = append(res.Results, tradingNotificationDeliveryResult{
				Recipient: tradingx.MaskWARecipient(recipient),
				OK:        false,
				Error:     maskRecipientInError(err.Error(), recipient),
			})
			continue
		}
		res.SentCount++
		res.Results = append(res.Results, tradingNotificationDeliveryResult{
			Recipient: tradingx.MaskWARecipient(recipient),
			OK:        true,
		})
	}
	res.OK = res.SentCount > 0 && res.FailedCount == 0
	if res.OK {
		res.Detail = fmt.Sprintf("Sent to %d/%d recipient(s)", res.SentCount, len(cfg.Recipients))
	} else if res.SentCount > 0 {
		res.Detail = fmt.Sprintf("Sent to %d/%d recipient(s); %d failed", res.SentCount, len(cfg.Recipients), res.FailedCount)
	} else {
		res.Detail = "Failed to send WhatsApp notification"
	}
	return res
}

// maskRecipientInError hides the recipient (and any other phone or secret) quoted by an OpenWA error.
func maskRecipientInError(msg, recipient string) string {
	if r := strings.TrimSpace(recipient); r != "" {
		masked := tradingx.MaskWARecipient(r)
		msg = strings.ReplaceAll(msg, tradingx.RecipientToChatID(r), masked)
		msg = strings.ReplaceAll(msg, r, masked)
	}
	return tradingx.SanitizeFreeText(msg)
}

func tradingNotificationDeliveryResultsInit(n int) tradingNotificationTestResponse {
	return tradingNotificationTestResponse{Results: make([]tradingNotificationDeliveryResult, 0, n)}
}

func (f *Features) buildTradingNotificationConfigResponse(ctx context.Context, cfg tradingx.WANotificationConfig) tradingNotificationConfigResponse {
	connected, sessions := f.listOpenWASessions(ctx)
	count := 0
	if list, err := tradingx.ListWARecipients(ctx, f.St.DB); err == nil {
		count = len(list)
	}
	// Numbers live in the recipients table and are only served masked.
	cfg.Recipients = []string{}
	return tradingNotificationConfigResponse{
		Config:         cfg,
		RecipientCount: count,
		WAConnected:    connected,
		Sessions:       sessions,
	}
}

// TradingNotificationsHandler serves /v1/trading/notifications/* (authenticated browser endpoints).
func (f *Features) TradingNotificationsHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rest := strings.TrimPrefix(r.URL.Path, "/v1/trading/notifications/")
		ctx := r.Context()

		switch {
		case rest == "config" && r.Method == http.MethodGet:
			cfg, err := tradingx.LoadWANotificationConfig(ctx, f.St.DB)
			if err != nil {
				problem.Write(w, r, http.StatusInternalServerError, "internal", "Failed to load Trading WhatsApp notification settings")
				return
			}
			writeJSON(w, http.StatusOK, f.buildTradingNotificationConfigResponse(ctx, cfg))

		case rest == "config" && r.Method == http.MethodPut:
			var in tradingx.WANotificationConfig
			dec := json.NewDecoder(io.LimitReader(r.Body, 32<<10))
			dec.DisallowUnknownFields()
			if err := dec.Decode(&in); err != nil {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
				return
			}
			extra := 0
			if list, lerr := tradingx.ListWARecipients(ctx, f.St.DB); lerr == nil {
				extra = len(list)
			}
			saved, err := tradingx.SaveWANotificationConfigWith(ctx, f.St.DB, in, extra)
			if err == nil {
				err = tradingx.SyncLegacyWARecipients(ctx, f.St.DB, saved)
			}
			if err != nil {
				if errors.Is(err, tradingx.ErrInvalidNotificationConfig) {
					problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, err.Error())
					return
				}
				problem.Write(w, r, http.StatusInternalServerError, "internal", "Failed to save Trading WhatsApp notification settings")
				return
			}
			f.record(ctx, "trading.notifications.config.update", "success", map[string]string{
				"enabled":    fmt.Sprintf("%t", saved.Enabled),
				"waSession":  saved.WASession,
				"recipients": fmt.Sprintf("%d", len(saved.Recipients)),
			})
			saved.Recipients = nil
			writeJSON(w, http.StatusOK, f.buildTradingNotificationConfigResponse(ctx, saved))

		case rest == "test" && r.Method == http.MethodPost:
			var cfg tradingx.WANotificationConfig
			body, _ := io.ReadAll(io.LimitReader(r.Body, 32<<10))
			if len(strings.TrimSpace(string(body))) > 0 {
				var in tradingx.WANotificationConfig
				dec := json.NewDecoder(strings.NewReader(string(body)))
				dec.DisallowUnknownFields()
				if err := dec.Decode(&in); err != nil {
					problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
					return
				}
				in.Enabled = true // enforce session & recipient validation for test sends
				validated, err := tradingx.ValidateWANotificationConfig(in)
				if err != nil {
					problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, err.Error())
					return
				}
				cfg = validated
			} else {
				loaded, err := tradingx.LoadWANotificationConfig(ctx, f.St.DB)
				if err != nil {
					problem.Write(w, r, http.StatusInternalServerError, "internal", "Failed to load Trading WhatsApp notification settings")
					return
				}
				loaded.Enabled = true
				loaded.Recipients = nil
				if list, lerr := tradingx.ListWARecipients(ctx, f.St.DB); lerr == nil {
					for _, rc := range list {
						if rc.Enabled {
							loaded.Recipients = append(loaded.Recipients, rc.Number)
						}
					}
				}
				validated, err := tradingx.ValidateWANotificationConfig(loaded)
				if err != nil {
					problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, err.Error())
					return
				}
				cfg = validated
			}
			if f.WA == nil {
				problem.Write(w, r, http.StatusConflict, "whatsapp_not_connected", "WhatsApp (OpenWA) is not connected")
				return
			}
			info, err := f.WA.Info(ctx)
			if err != nil || !info.Connected {
				problem.Write(w, r, http.StatusConflict, "whatsapp_not_connected", "WhatsApp (OpenWA) is not connected")
				return
			}
			instrumentLabel := tradingx.FormatInstrumentLabel("")
			if f.Trading != nil {
				stCtx, cancel := context.WithTimeout(ctx, 2*time.Second)
				var st struct {
					Instrument string `json:"instrument"`
				}
				if _, err := f.Trading.ForwardJSON(stCtx, http.MethodGet, "/v1/trading/status", nil, "", &st); err == nil && strings.TrimSpace(st.Instrument) != "" {
					instrumentLabel = tradingx.FormatInstrumentLabel(st.Instrument)
				}
				cancel()
			}
			testMsg := fmt.Sprintf("🔔 *Tes Notifikasi Trading Nyxholm*\n• Sesi WhatsApp: `%s`\n• Penerima: %d nomor\n• Instrumen Aktif: *%s*\n• Status: Siap menerima notifikasi Open, Close & Update SL/TP (Break-Even / SL+) %s.", cfg.WASession, len(cfg.Recipients), instrumentLabel, instrumentLabel)
			result := f.dispatchTradingWANotification(ctx, cfg, testMsg)
			writeJSON(w, http.StatusOK, result)

		case rest == "preview" && r.Method == http.MethodGet:
			f.handleWAPreview(w, r)

		case rest == "recipients" || strings.HasPrefix(rest, "recipients/"):
			f.handleWARecipients(ctx, w, r, strings.Trim(strings.TrimPrefix(rest, "recipients"), "/"))

		default:
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		}
	})
}

// appendPublicChartLink adds the read-only public chart link as the last line of a WhatsApp message.
func appendPublicChartLink(text, link string) string {
	if link == "" || strings.Contains(text, link) {
		return text
	}
	return strings.TrimRight(text, "\n") + "\n\n📈 Chart live: " + link
}
