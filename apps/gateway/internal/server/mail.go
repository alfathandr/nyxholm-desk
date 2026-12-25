package server

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/mailx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/outlookx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

const maxMailImage = 8 << 20

var imageTypes = map[string]bool{"image/png": true, "image/jpeg": true, "image/gif": true, "image/webp": true, "image/avif": true, "image/bmp": true, "image/x-icon": true}

// MailHandler serves /v1/mail/*: the remote-image proxy, outbox (undo and scheduled send), snooze, settings, and Outlook Mail.
// The session gate is applied by the caller.
func (f *Features) MailHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasPrefix(r.URL.Path, "/v1/mail/outlook/") || r.URL.Path == "/v1/mail/outlook" {
			f.outlookMail(w, r)
			return
		}
		rest := strings.TrimPrefix(r.URL.Path, "/v1/mail/")
		ctx := r.Context()
		bad := func() { problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Bad Request") }
		decode := func(v any, limit int64) bool {
			defer func() { _ = r.Body.Close() }()
			return json.NewDecoder(io.LimitReader(r.Body, limit)).Decode(v) == nil
		}
		fail := func(err error) {
			switch {
			case errors.Is(err, mailx.ErrInvalid):
				bad()
			case errors.Is(err, mailx.ErrNotFound):
				problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
			default:
				problem.Write(w, r, http.StatusInternalServerError, "internal", "Internal Server Error")
			}
		}
		switch {
		case rest == "image" && r.Method == http.MethodGet:
			f.mailImage(w, r)

		case rest == "outbox" && r.Method == http.MethodGet:
			items, err := f.Mail.Outbox(ctx)
			if err != nil {
				fail(err)
				return
			}
			writeJSON(w, http.StatusOK, map[string]any{"items": items})
		case rest == "outbox" && r.Method == http.MethodPost:
			var in struct {
				Account   string `json:"account"`
				Raw       string `json:"raw"`
				ThreadID  string `json:"threadId"`
				Subject   string `json:"subject"`
				SendAt    int64  `json:"sendAt"`
				Scheduled bool   `json:"scheduled"`
			}
			if !decode(&in, mailx.MaxBodyBytes) {
				bad()
				return
			}
			at := f.clock().Add(time.Duration(f.Mail.GetSettings(ctx).UndoSeconds) * time.Second) // undo window (MAIL-25)
			if in.Scheduled && in.SendAt > 0 {
				at = time.Unix(in.SendAt, 0)
			}
			id, err := f.Mail.Enqueue(ctx, in.Account, in.Raw, in.ThreadID, in.Subject, at, in.Scheduled)
			if err != nil {
				fail(err)
				return
			}
			f.record(ctx, "mail.queue", "success", map[string]string{"scheduled": boolStr(in.Scheduled)})
			writeJSON(w, http.StatusOK, map[string]any{"id": id, "sendAt": at.Unix()})
		case strings.HasPrefix(rest, "outbox/") && r.Method == http.MethodDelete:
			if err := f.Mail.Cancel(ctx, strings.TrimPrefix(rest, "outbox/")); err != nil {
				fail(err)
				return
			}
			w.WriteHeader(http.StatusNoContent)

		case rest == "snooze" && r.Method == http.MethodGet:
			items, err := f.Mail.Snoozed(ctx)
			if err != nil {
				fail(err)
				return
			}
			writeJSON(w, http.StatusOK, map[string]any{"items": items})
		case rest == "snooze" && r.Method == http.MethodPost:
			var in struct {
				Account  string `json:"account"`
				ThreadID string `json:"threadId"`
				LabelID  string `json:"labelId"`
				Until    int64  `json:"until"`
			}
			if !decode(&in, 8<<10) {
				bad()
				return
			}
			id, err := f.Mail.Snooze(ctx, in.Account, in.ThreadID, in.LabelID, time.Unix(in.Until, 0))
			if err != nil {
				fail(err)
				return
			}
			writeJSON(w, http.StatusOK, map[string]any{"id": id})
		case strings.HasPrefix(rest, "snooze/") && r.Method == http.MethodDelete:
			if err := f.Mail.Unsnooze(ctx, strings.TrimPrefix(rest, "snooze/")); err != nil {
				fail(err)
				return
			}
			w.WriteHeader(http.StatusNoContent)

		case rest == "settings" && r.Method == http.MethodGet:
			writeJSON(w, http.StatusOK, f.Mail.GetSettings(ctx))
		case rest == "settings" && r.Method == http.MethodPut:
			var in mailx.Settings
			if !decode(&in, 16<<10) {
				bad()
				return
			}
			if err := f.Mail.PutSettings(ctx, in); err != nil {
				fail(err)
				return
			}
			writeJSON(w, http.StatusOK, f.Mail.GetSettings(ctx))
		default:
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		}
	})
}

// mailImage fetches a remote email image on behalf of the browser so the sender never sees the user's IP, cookies or Referer (MAIL-14).
// Only https images of known raster types, at most 8 MB; private and loopback destinations are blocked at dial time by the egress policy.
func (f *Features) mailImage(w http.ResponseWriter, r *http.Request) {
	u, err := url.Parse(r.URL.Query().Get("url"))
	if err != nil || u.Scheme != "https" || u.Host == "" || u.User != nil || len(u.String()) > 2048 {
		problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Bad Request")
		return
	}
	// #nosec G704 -- https only; f.Pub dials through the egress policy that rejects private/loopback/link-local addresses (incl. after redirects).
	req, err := http.NewRequestWithContext(r.Context(), http.MethodGet, u.String(), nil)
	if err != nil {
		problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Bad Request")
		return
	}
	req.Header.Set("Accept", "image/*")
	req.Header.Set("User-Agent", "Mozilla/5.0 (compatible; image proxy)")
	resp, err := f.Pub.Do(req) // #nosec G704 -- see above
	if err != nil {
		problem.Write(w, r, http.StatusBadGateway, "upstream_failed", "Image unavailable")
		return
	}
	defer func() { _ = resp.Body.Close() }()
	ct := strings.ToLower(strings.TrimSpace(strings.Split(resp.Header.Get("Content-Type"), ";")[0]))
	if resp.StatusCode != http.StatusOK || !imageTypes[ct] {
		problem.Write(w, r, http.StatusUnsupportedMediaType, "unsupported_media", "Not a supported image")
		return
	}
	b, err := io.ReadAll(io.LimitReader(resp.Body, maxMailImage+1))
	if err != nil || len(b) > maxMailImage {
		problem.Write(w, r, http.StatusRequestEntityTooLarge, problem.CodeTooLarge, "Image too large")
		return
	}
	w.Header().Set("Content-Type", ct)
	w.Header().Set("Cache-Control", "private, max-age=3600")
	w.Header().Set("Content-Security-Policy", "sandbox")
	_, _ = w.Write(b) // #nosec G705 -- raster image bytes with a pinned image content type, sandboxed, nosniff
}

// GmailPushVerifier checks the OIDC token Pub/Sub attaches to every push delivery.
type GmailPushVerifier struct {
	Verify   func(ctx context.Context, raw, audience string) (email string, verified bool, err error)
	Audience string
	Email    string // the push subscription's service account
}

// GmailHook is POST /hooks/gmail (Pub/Sub push, MAIL-04). The bearer token must be a Google ID token for the configured audience and
// service account; the payload only names the mailbox and history id, so it triggers the normal watch tick instead of being trusted.
func (f *Features) GmailHook() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer func() { _ = r.Body.Close() }()
		v := f.GmailPush
		raw := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
		if v == nil || v.Verify == nil || raw == "" || raw == r.Header.Get("Authorization") {
			problem.Write(w, r, http.StatusUnauthorized, problem.CodeUnauthenticated, "Unauthorized")
			return
		}
		email, verified, err := v.Verify(r.Context(), raw, v.Audience)
		if err != nil || !verified || !strings.EqualFold(email, v.Email) {
			problem.Write(w, r, http.StatusUnauthorized, problem.CodeUnauthenticated, "Unauthorized")
			return
		}
		var in struct {
			Message struct {
				Data string `json:"data"`
			} `json:"message"`
		}
		if json.NewDecoder(io.LimitReader(r.Body, 64<<10)).Decode(&in) != nil {
			problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Bad Request")
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 20*time.Second)
		defer cancel()
		_, _ = f.Mail.WatchTick(ctx) // new mail raises the usual notifications
		if f.Hub != nil {
			f.Hub.Publish("mail", json.RawMessage(`{"changed":true}`))
		}
		w.WriteHeader(http.StatusNoContent)
	})
}

func (f *Features) outlookMail(w http.ResponseWriter, r *http.Request) {
	if f.Outlook == nil {
		problem.Write(w, r, http.StatusServiceUnavailable, "outlook_unconfigured", "Outlook integration is unavailable")
		return
	}
	ctx := r.Context()
	stepUp := func() bool {
		if err := f.Auth.RequireOperationStepUp(ctx, r); err != nil {
			problem.Write(w, r, http.StatusForbidden, problem.CodeStepUpRequired, "Step-up verification required")
			return false
		}
		return true
	}
	bad := func() { problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Bad Request") }
	decode := func(v any, limit int64) bool {
		defer func() { _ = r.Body.Close() }()
		return json.NewDecoder(io.LimitReader(r.Body, limit)).Decode(v) == nil
	}
	fail := func(err error) {
		switch {
		case errors.Is(err, outlookx.ErrUnconfigured):
			problem.Write(w, r, http.StatusServiceUnavailable, "outlook_unconfigured", "Microsoft OAuth is not configured")
		case errors.Is(err, outlookx.ErrInvalid):
			bad()
		case errors.Is(err, outlookx.ErrNotFound):
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		case errors.Is(err, outlookx.ErrReconnect):
			problem.Write(w, r, http.StatusConflict, "outlook_reconnect_required", "Outlook authorization must be renewed")
		case errors.Is(err, outlookx.ErrRateLimited):
			problem.Write(w, r, http.StatusTooManyRequests, problem.CodeRateLimited, "Too many pending authorizations")
		case errors.Is(err, outlookx.ErrUpstream):
			problem.Write(w, r, http.StatusBadGateway, "upstream_failed", "Microsoft Graph is unavailable")
		default:
			problem.Write(w, r, http.StatusInternalServerError, "internal", "Internal Server Error")
		}
	}

	esc := strings.TrimPrefix(r.URL.EscapedPath(), "/v1/mail/outlook/")
	esc = strings.TrimSuffix(esc, "/")
	rawParts := strings.Split(esc, "/")
	parts := make([]string, 0, len(rawParts))
	for _, p := range rawParts {
		if p == "" {
			continue
		}
		u, err := url.PathUnescape(p)
		if err != nil {
			bad()
			return
		}
		parts = append(parts, u)
	}

	// OAuth config and start endpoints (not account-scoped).
	if len(parts) == 1 && parts[0] == "config" {
		switch r.Method {
		case http.MethodGet:
			writeJSON(w, http.StatusOK, f.Outlook.ConfigStatus(ctx))
		case http.MethodPut:
			if !stepUp() {
				return
			}
			var in outlookx.SaveConfigInput
			if !decode(&in, 16<<10) {
				bad()
				return
			}
			st, err := f.Outlook.SaveConfig(ctx, in)
			if err != nil {
				fail(err)
				return
			}
			f.record(ctx, "mail.outlook.config", audit.Success, map[string]string{"tenant": st.Tenant})
			writeJSON(w, http.StatusOK, st)
		default:
			problem.MethodNotAllowed(w, r, "GET, PUT")
		}
		return
	}
	if len(parts) == 1 && parts[0] == "start" && r.Method == http.MethodPost {
		if !stepUp() {
			return
		}
		var in struct {
			Hint string `json:"hint"`
		}
		_ = decode(&in, 8<<10)
		u, err := f.Outlook.StartOAuth(ctx, in.Hint)
		if err != nil {
			fail(err)
			return
		}
		writeJSON(w, http.StatusOK, map[string]string{"url": u})
		return
	}

	// Account-scoped routes: /v1/mail/outlook/{acct}/...
	if len(parts) < 2 {
		problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		return
	}
	acct := parts[0]
	res := parts[1:]

	switch {
	case len(res) == 1 && res[0] == "profile" && r.Method == http.MethodGet:
		p, err := f.Outlook.Profile(ctx, acct)
		if err != nil {
			fail(err)
			return
		}
		writeJSON(w, http.StatusOK, p)

	case len(res) == 1 && res[0] == "folders" && r.Method == http.MethodGet:
		labels, err := f.Outlook.ListFolders(ctx, acct)
		if err != nil {
			fail(err)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"labels": labels})

	case len(res) == 1 && res[0] == "folders" && r.Method == http.MethodPost:
		var in struct {
			Name string `json:"name"`
		}
		if !decode(&in, 8<<10) {
			bad()
			return
		}
		l, err := f.Outlook.CreateFolder(ctx, acct, in.Name)
		if err != nil {
			fail(err)
			return
		}
		writeJSON(w, http.StatusOK, l)

	case len(res) == 1 && res[0] == "threads" && r.Method == http.MethodGet:
		q := r.URL.Query()
		maxItems, _ := strconv.Atoi(q.Get("max"))
		list, err := f.Outlook.ListThreads(ctx, acct, q.Get("label"), q.Get("q"), q.Get("pageToken"), maxItems)
		if err != nil {
			fail(err)
			return
		}
		writeJSON(w, http.StatusOK, list)

	case len(res) == 2 && res[0] == "threads" && r.Method == http.MethodGet:
		full := r.URL.Query().Get("format") == "full"
		tv, err := f.Outlook.GetThread(ctx, acct, res[1], full)
		if err != nil {
			fail(err)
			return
		}
		writeJSON(w, http.StatusOK, tv)

	case len(res) == 2 && res[0] == "threads" && r.Method == http.MethodDelete:
		if !stepUp() {
			return
		}
		if err := f.Outlook.DeleteThreadForever(ctx, acct, res[1]); err != nil {
			fail(err)
			return
		}
		f.record(ctx, "mail.outlook.delete", audit.Success, map[string]string{"account": acct})
		w.WriteHeader(http.StatusNoContent)

	case len(res) == 3 && res[0] == "threads" && res[2] == "modify" && r.Method == http.MethodPost:
		var in struct {
			AddLabelIds    []string `json:"addLabelIds"`
			RemoveLabelIds []string `json:"removeLabelIds"`
		}
		if !decode(&in, 16<<10) {
			bad()
			return
		}
		if err := f.Outlook.ModifyThread(ctx, acct, res[1], in.AddLabelIds, in.RemoveLabelIds); err != nil {
			fail(err)
			return
		}
		w.WriteHeader(http.StatusNoContent)

	case len(res) == 3 && res[0] == "threads" && res[2] == "trash" && r.Method == http.MethodPost:
		if err := f.Outlook.TrashThread(ctx, acct, res[1]); err != nil {
			fail(err)
			return
		}
		w.WriteHeader(http.StatusNoContent)

	case len(res) == 3 && res[0] == "threads" && res[2] == "untrash" && r.Method == http.MethodPost:
		if err := f.Outlook.UntrashThread(ctx, acct, res[1]); err != nil {
			fail(err)
			return
		}
		w.WriteHeader(http.StatusNoContent)

	case len(res) == 1 && res[0] == "empty" && r.Method == http.MethodPost:
		if !stepUp() {
			return
		}
		var in struct {
			Folder string `json:"folder"`
		}
		if !decode(&in, 4<<10) {
			bad()
			return
		}
		n, err := f.Outlook.EmptyFolder(ctx, acct, in.Folder)
		if err != nil {
			fail(err)
			return
		}
		f.record(ctx, "mail.outlook.empty", audit.Success, map[string]string{"account": acct, "folder": in.Folder, "deleted": strconv.Itoa(n)})
		writeJSON(w, http.StatusOK, map[string]int{"deleted": n})

	case len(res) == 4 && res[0] == "messages" && res[2] == "attachments" && r.Method == http.MethodGet:
		raw, ct, err := f.Outlook.AttachmentBytes(ctx, acct, res[1], res[3])
		if err != nil {
			fail(err)
			return
		}
		w.Header().Set("Content-Type", ct)
		w.Header().Set("Cache-Control", "private, max-age=300")
		w.Header().Set("Content-Security-Policy", "sandbox")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		_, _ = w.Write(raw) // #nosec G705 -- sandboxed, nosniff email attachment download

	case len(res) == 1 && res[0] == "contacts" && r.Method == http.MethodGet:
		contacts, err := f.Outlook.SearchContacts(ctx, acct, r.URL.Query().Get("q"))
		if err != nil {
			fail(err)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"contacts": contacts})

	default:
		problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
	}
}

// MicrosoftOAuthCallback serves GET /v1/integrations/microsoft/callback (behind AccessGate, matching GoogleOAuthCallback).
func (f *Features) MicrosoftOAuthCallback() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx := r.Context()
		mailURL := strings.TrimRight(f.AppOrigin.String(), "/") + "/mail"
		if f.Outlook == nil {
			http.Redirect(w, r, mailURL+"?link_error=unconfigured", http.StatusFound)
			return
		}
		q := r.URL.Query()
		if q.Get("error") != "" || q.Get("code") == "" || q.Get("state") == "" {
			f.record(ctx, audit.ActionIntegrationLinked, audit.Denied, map[string]string{"provider": "outlook", "reason": "denied"})
			http.Redirect(w, r, mailURL+"?link_error=denied", http.StatusFound)
			return
		}
		res, err := f.Outlook.CompleteOAuth(ctx, q.Get("code"), q.Get("state"))
		if err != nil {
			reason := "failed"
			switch {
			case errors.Is(err, outlookx.ErrState):
				reason = "state"
			case errors.Is(err, outlookx.ErrExchange):
				reason = "exchange"
			case errors.Is(err, outlookx.ErrNoRefresh):
				reason = "refresh"
			case errors.Is(err, outlookx.ErrUnconfigured):
				reason = "unconfigured"
			}
			f.record(ctx, audit.ActionIntegrationLinked, audit.Failure, map[string]string{"provider": "outlook", "reason": reason})
			http.Redirect(w, r, mailURL+"?link_error="+reason, http.StatusFound)
			return
		}
		f.record(ctx, audit.ActionIntegrationLinked, audit.Success, map[string]string{"provider": "outlook", "account": res.Email})
		http.Redirect(w, r, mailURL+"?linked=outlook", http.StatusFound)
	})
}
