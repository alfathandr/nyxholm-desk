package server

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"time"

	"github.com/google/uuid"
	openapi_types "github.com/oapi-codegen/runtime/types"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/aiquota"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/aix"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/cfx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/drive"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/escrow"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/events"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/exnessacct"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/gapi"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/ghx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/googleauth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/hibp"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/integrations"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/mailx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/mcptoken"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/middleware"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/monitor"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/outlookx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/planner"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/r2x"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/revenue"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sftpx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/status"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/vaultsvc"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax"
)

// Features holds the services behind the Fase 0 operations (vault bundle, backups, integrations, HIBP).
type Features struct {
	Auth   *auth.Service
	Vault  *vaultsvc.Service
	Sched  *vaultsvc.Scheduler // optional
	Ints   *integrations.Service
	Google *googleauth.Flow // nil when Google OAuth is not configured
	// GoogleA is the Workspace (project A, Internal) client for Mail accounts; nil = use Google for every account.
	GoogleA *googleauth.Flow
	HIBP    *hibp.Client
	Audit   *audit.Recorder
	Flush   *audit.Flusher
	St      *store.Store
	Status  *status.Service
	Log     *slog.Logger
	SSH     *sshx.Manager
	Mon     *monitor.Service
	Conns   *sftpx.Manager
	Xfer    *sftpx.Engine
	Fwds    *sftpx.Forwards
	Up      *monitor.Uptime
	Bak     *monitor.Backups
	Dom     *monitor.Domains
	Notif   *monitor.Notifier
	Rev     *revenue.Service
	AI      *aix.Service
	AIQuota *aiquota.Service
	CF      *cfx.Service
	GAPI    *gapi.Service
	Mail    *mailx.Service
	Outlook *outlookx.Service
	WA      *wax.Service
	Hermes  *hermesx.Service
	Trading *tradingx.Service
	// TradingFX converts account-currency amounts to IDR for WhatsApp trade alerts (nil = off).
	TradingFX tradingx.IDRConverter
	// ExnessAcct is the sealed Exness account registry.
	ExnessAcct *exnessacct.Service
	// MCPTokens holds bearer tokens for the Trading MCP endpoint.
	MCPTokens *mcptoken.Service
	GH        *ghx.Service
	R2        *r2x.Service
	Cal       *planner.Watch
	// GmailPush verifies Pub/Sub deliveries; nil = push disabled.
	GmailPush *GmailPushVerifier
	Hub       *events.Hub
	// Pub reaches public hosts only (remote email images).
	Pub  *http.Client
	runs runbookRuns
	// AppOrigin is where the browser is redirected after the OAuth callback.
	AppOrigin *url.URL
	// APIOrigin is where OpenWA and GitHub deliver webhooks (api.<domain>).
	APIOrigin *url.URL
	now       func() time.Time
}

func (f *Features) clock() time.Time {
	if f.now != nil {
		return f.now()
	}
	return time.Now()
}

func (f *Features) record(ctx context.Context, action, outcome string, detail map[string]string) {
	f.recordActor(ctx, "", action, outcome, detail)
}

// recordActor writes an audit entry. An empty actor falls back to the session principal's email.
func (f *Features) recordActor(ctx context.Context, actor, action, outcome string, detail map[string]string) {
	ip := ""
	if r := httpctx.Request(ctx); r != nil {
		ip = middleware.ClientIP(r)
	}
	if actor == "" {
		if p, ok := auth.PrincipalFrom(ctx); ok {
			actor = p.Email
		}
	}
	f.Audit.Record(ctx, audit.Entry{Action: action, Outcome: outcome, Actor: actor, IP: ip, Detail: detail})
}

// vaultErr maps service errors to problem responses with stable codes the UI understands.
func vaultErr(err error) error {
	switch {
	case errors.Is(err, vaultsvc.ErrNotFound):
		return problem.Err(http.StatusNotFound, "no_vault", "No vault yet")
	case errors.Is(err, vaultsvc.ErrNotLinked):
		return problem.Err(http.StatusConflict, "google_not_linked", "Google account is not linked")
	case errors.Is(err, vaultsvc.ErrReconnect):
		return problem.Err(http.StatusConflict, "google_reconnect_required", "Google authorization must be renewed")
	case errors.Is(err, vaultsvc.ErrConflict):
		return problem.Err(http.StatusPreconditionFailed, problem.CodeStaleVersion, "The vault changed elsewhere")
	case errors.Is(err, vaultsvc.ErrPrecond):
		return problem.Err(http.StatusPreconditionRequired, "precondition_required", "If-Match or If-None-Match is required")
	case errors.Is(err, vaultsvc.ErrInvalid), errors.Is(err, vaultsvc.ErrBadKey):
		return problem.ErrBadRequest
	case errors.Is(err, vaultsvc.ErrNoBackup):
		return problem.Err(http.StatusServiceUnavailable, "backup_unconfigured", "Backup storage is not configured")
	}
	return err
}

// ---------- vault bundle ----------

func (f *Features) GetVaultBundle(ctx context.Context, _ api.GetVaultBundleRequestObject) (api.GetVaultBundleResponseObject, error) {
	data, etag, err := f.Vault.Get(ctx)
	if err != nil {
		return nil, vaultErr(err)
	}
	return api.GetVaultBundle200ApplicationoctetStreamResponse{
		Body: bytes.NewReader(data), ContentLength: int64(len(data)), Headers: api.GetVaultBundle200ResponseHeaders{ETag: &etag},
	}, nil
}

func (f *Features) PutVaultBundle(ctx context.Context, req api.PutVaultBundleRequestObject) (api.PutVaultBundleResponseObject, error) {
	data, err := io.ReadAll(io.LimitReader(req.Body, drive.MaxBundleBytes+1))
	if err != nil {
		return nil, problem.ErrBadRequest
	}
	ifMatch := ""
	if req.Params.IfMatch != nil {
		ifMatch = *req.Params.IfMatch
	}
	ifNone := req.Params.IfNoneMatch != nil && *req.Params.IfNoneMatch == "*"
	etag, err := f.Vault.Put(ctx, data, ifMatch, ifNone)
	if err != nil {
		if errors.Is(err, vaultsvc.ErrConflict) {
			f.record(ctx, audit.ActionVaultWrite, audit.Denied, map[string]string{"reason": "stale"})
		}
		return nil, vaultErr(err)
	}
	if f.Sched != nil {
		f.Sched.NotifyWrite(f.clock())
	}
	f.record(ctx, audit.ActionVaultWrite, audit.Success, map[string]string{"bytes": itoa(len(data))})
	return api.PutVaultBundle200Response{Headers: api.PutVaultBundle200ResponseHeaders{ETag: &etag}}, nil
}

func (f *Features) BackupVault(ctx context.Context, _ api.BackupVaultRequestObject) (api.BackupVaultResponseObject, error) {
	b, did, err := f.Vault.Backup(ctx, false)
	if err != nil {
		return nil, vaultErr(err)
	}
	if did {
		f.record(ctx, audit.ActionVaultBackup, audit.Success, map[string]string{"key": b.Key})
	}
	return api.BackupVault200JSONResponse{Key: b.Key, CreatedAt: b.CreatedAt, SizeBytes: int(b.SizeBytes)}, nil
}

func (f *Features) ListVaultBackups(ctx context.Context, _ api.ListVaultBackupsRequestObject) (api.ListVaultBackupsResponseObject, error) {
	list, err := f.Vault.ListBackups(ctx)
	if err != nil {
		return nil, vaultErr(err)
	}
	items := make([]api.BackupResult, 0, len(list))
	for _, b := range list {
		items = append(items, api.BackupResult{Key: b.Key, CreatedAt: b.CreatedAt, SizeBytes: int(b.SizeBytes)})
	}
	return api.ListVaultBackups200JSONResponse{Items: items}, nil
}

func (f *Features) GetVaultBackup(ctx context.Context, req api.GetVaultBackupRequestObject) (api.GetVaultBackupResponseObject, error) {
	data, err := f.Vault.GetBackup(ctx, req.Key)
	if err != nil {
		return nil, vaultErr(err)
	}
	f.record(ctx, audit.ActionVaultRestore, audit.Success, map[string]string{"key": req.Key, "stage": "download"})
	return api.GetVaultBackup200ApplicationoctetStreamResponse{Body: bytes.NewReader(data), ContentLength: int64(len(data))}, nil
}

// ---------- integrations ----------

func (f *Features) ListIntegrations(ctx context.Context, _ api.ListIntegrationsRequestObject) (api.ListIntegrationsResponseObject, error) {
	recs, err := f.Ints.List(ctx)
	if err != nil {
		return nil, err
	}
	items := make([]api.Integration, 0, len(recs))
	for _, r := range recs {
		id, _ := uuid.Parse(r.ID)
		acct := r.Account
		scopes := r.Scopes
		items = append(items, api.Integration{
			Id: id, Provider: api.IntegrationProvider(r.Provider), Label: r.Label, Account: &acct, Scopes: &scopes,
			Status: api.IntegrationStatus(r.Status), CheckedAt: r.CheckedAt,
		})
	}
	return api.ListIntegrations200JSONResponse{Items: items}, nil
}

func (f *Features) ListEscrowBlobs(ctx context.Context, _ api.ListEscrowBlobsRequestObject) (api.ListEscrowBlobsResponseObject, error) {
	blobs, err := f.Ints.EscrowBlobs(ctx)
	if err != nil {
		return nil, err
	}
	items := make([]api.EscrowBlob, 0, len(blobs))
	for _, b := range blobs {
		id, _ := uuid.Parse(b.IntegrationID)
		items = append(items, api.EscrowBlob{IntegrationId: id, Provider: b.Provider, Blob: base64.RawURLEncoding.EncodeToString(b.Blob)})
	}
	return api.ListEscrowBlobs200JSONResponse{Items: items}, nil
}

func (f *Features) DisconnectIntegration(ctx context.Context, req api.DisconnectIntegrationRequestObject) (api.DisconnectIntegrationResponseObject, error) {
	id := req.Id.String()
	recs, err := f.Ints.List(ctx)
	if err != nil {
		return nil, err
	}
	var provider string
	for _, r := range recs {
		if r.ID == id {
			provider = r.Provider
		}
	}
	if provider == "" {
		return nil, problem.ErrNotFound
	}
	if provider == integrations.ProviderGoogle {
		if err := f.Auth.RequireStepUp(ctx, httpctx.Request(ctx)); err != nil {
			return nil, err
		}
	}
	if provider == integrations.ProviderGoogle && f.Google != nil {
		if secret, err := f.Ints.Secret(ctx, id); err == nil {
			var t struct {
				RefreshToken string `json:"refresh_token"`
			}
			if json.Unmarshal(secret, &t) == nil && t.RefreshToken != "" {
				f.Google.RevokeQuietly(ctx, t.RefreshToken, "") // best effort; the grant also disappears from our side below
			}
		}
	}
	if err := f.Ints.Delete(ctx, id); err != nil {
		if errors.Is(err, integrations.ErrNotFound) {
			return nil, problem.ErrNotFound
		}
		return nil, err
	}
	f.record(ctx, audit.ActionIntegrationDrop, audit.Success, map[string]string{"provider": provider})
	return api.DisconnectIntegration204Response{}, nil
}

func (f *Features) RegisterEscrowKey(ctx context.Context, req api.RegisterEscrowKeyRequestObject) (api.RegisterEscrowKeyResponseObject, error) {
	if req.Body == nil {
		return nil, problem.ErrBadRequest
	}
	if err := f.Ints.RegisterEscrowKey(ctx, req.Body.PublicKey); err != nil {
		if _, perr := escrow.ParsePublicKey(req.Body.PublicKey); perr != nil {
			return nil, problem.ErrBadRequest
		}
		return nil, err
	}
	f.record(ctx, audit.ActionEscrowKey, audit.Success, nil)
	return api.RegisterEscrowKey204Response{}, nil
}

func (f *Features) RestoreIntegrations(ctx context.Context, req api.RestoreIntegrationsRequestObject) (api.RestoreIntegrationsResponseObject, error) {
	if req.Body == nil || len(req.Body.Blobs) > 64 {
		return nil, problem.ErrBadRequest
	}
	blobs := make([]integrations.EscrowBlob, 0, len(req.Body.Blobs))
	for _, b := range req.Body.Blobs {
		raw, err := base64.RawURLEncoding.DecodeString(b.Blob)
		if err != nil {
			return nil, problem.ErrBadRequest
		}
		blobs = append(blobs, integrations.EscrowBlob{IntegrationID: b.IntegrationId.String(), Provider: b.Provider, Blob: raw})
	}
	n, err := f.Ints.Restore(ctx, req.Body.EscrowPrivateKey, blobs)
	if err != nil {
		f.record(ctx, audit.ActionIntegrationRestore, audit.Failure, map[string]string{"restored": itoa(n)})
		if errors.Is(err, escrow.ErrOpen) {
			return nil, problem.Err(http.StatusBadRequest, "restore_failed", "The integration backup could not be opened")
		}
		return nil, problem.ErrBadRequest
	}
	f.record(ctx, audit.ActionIntegrationRestore, audit.Success, map[string]string{"restored": itoa(n)})
	return api.RestoreIntegrations200JSONResponse{Restored: n}, nil
}

// ---------- Google OAuth ----------

func (f *Features) StartGoogleOAuth(ctx context.Context, req api.StartGoogleOAuthRequestObject) (api.StartGoogleOAuthResponseObject, error) {
	if f.Google == nil {
		return nil, problem.Err(http.StatusServiceUnavailable, "google_unconfigured", "Google OAuth is not configured")
	}
	body := req.Body
	var (
		flow = f.Google
		o    googleauth.StartOptions
	)
	switch body.Role {
	case "primary":
		// Linking is allowed right after onboarding; replacing an existing link needs a fresh passkey check (blueprint §4.5).
		if existing, err := f.Ints.ByProvider(ctx, integrations.ProviderGoogle); err != nil {
			return nil, err
		} else if existing != nil {
			if err := f.Auth.RequireStepUp(ctx, httpctx.Request(ctx)); err != nil {
				return nil, err
			}
		}
		o = googleauth.StartOptions{Purpose: "primary"}
	case "planner":
		// Planner extends the parent account's grant (Calendar, Tasks, Drive file).
		if existing, err := f.Ints.ByProvider(ctx, integrations.ProviderGoogle); err != nil {
			return nil, err
		} else if existing == nil {
			return nil, problem.Err(http.StatusConflict, "google_not_linked", "Google account is not linked")
		}
		if err := f.Auth.RequireOperationStepUp(ctx, httpctx.Request(ctx)); err != nil {
			return nil, err
		}
		o = googleauth.StartOptions{Purpose: "planner", Scopes: googleauth.PlannerScopes, Required: []string{googleauth.ScopeDriveAppData, googleauth.ScopeCalendar, googleauth.ScopeTasks, googleauth.ScopeDriveFile}}
	case "mail":
		if err := f.Auth.RequireOperationStepUp(ctx, httpctx.Request(ctx)); err != nil {
			return nil, err
		}
		if deref(body.Project) == "a" && f.GoogleA != nil {
			flow = f.GoogleA
		}
		scopes := googleauth.MailScopes
		if deref(body.FullAccess) {
			scopes = append(append([]string{}, scopes...), googleauth.ScopeMailFull)
		}
		o = googleauth.StartOptions{Purpose: "mail", AnyAccount: true, Hint: deref(body.Hint), Scopes: scopes, Required: []string{googleauth.ScopeGmailModify}}
	default:
		return nil, problem.ErrBadRequest
	}
	u, err := flow.StartWith(o)
	if err != nil {
		return nil, problem.Err(http.StatusTooManyRequests, problem.CodeRateLimited, "Too many pending authorizations")
	}
	return api.StartGoogleOAuth200JSONResponse{Url: u}, nil
}

func (f *Features) redirect(to string) (api.GoogleOAuthCallbackResponseObject, error) {
	return api.GoogleOAuthCallback302Response{Headers: api.GoogleOAuthCallback302ResponseHeaders{Location: to}}, nil
}

func (f *Features) GoogleOAuthCallback(ctx context.Context, req api.GoogleOAuthCallbackRequestObject) (api.GoogleOAuthCallbackResponseObject, error) {
	home := f.AppOrigin.String() + "/"
	if f.Google == nil {
		return f.redirect(home + "?link_error=unconfigured")
	}
	if req.Params.Error != nil || req.Params.Code == nil || req.Params.State == nil {
		f.record(ctx, audit.ActionIntegrationLinked, audit.Denied, map[string]string{"provider": "google", "reason": "denied"})
		return f.redirect(home + "?link_error=denied")
	}
	res, err := f.Google.Complete(ctx, *req.Params.Code, *req.Params.State)
	project := "b"
	if errors.Is(err, googleauth.ErrState) && f.GoogleA != nil { // the state may belong to the Workspace client
		if r2, err2 := f.GoogleA.Complete(ctx, *req.Params.Code, *req.Params.State); !errors.Is(err2, googleauth.ErrState) {
			res, err, project = r2, err2, "a"
		}
	}
	if err != nil {
		reason := "failed"
		switch {
		case errors.Is(err, googleauth.ErrState):
			reason = "state"
		case errors.Is(err, googleauth.ErrAccount):
			reason = "account"
		case errors.Is(err, googleauth.ErrScope):
			reason = "scope"
		case errors.Is(err, googleauth.ErrExchange):
			reason = "exchange"
		case errors.Is(err, googleauth.ErrNoRefresh):
			reason = "refresh"
		}
		f.record(ctx, audit.ActionIntegrationLinked, audit.Failure, map[string]string{"provider": "google", "reason": reason})
		return f.redirect(home + "?link_error=" + reason)
	}
	secret, _ := json.Marshal(map[string]string{"refresh_token": res.RefreshToken, "project": project})
	provider, linked := integrations.ProviderGoogle, "google"
	if res.Purpose == "mail" {
		provider, linked = integrations.ProviderGmail, "mail"
	}
	if _, err := f.Ints.Upsert(ctx, provider, res.Email, res.Email, res.Scopes, secret); err != nil {
		f.Log.Error("store google integration failed", "err", err)
		return f.redirect(home + "?link_error=failed")
	}
	f.record(ctx, audit.ActionIntegrationLinked, audit.Success, map[string]string{"provider": provider, "account": res.Email, "purpose": res.Purpose})
	dest := home + "?linked=" + linked
	if res.Purpose == "mail" {
		dest = home + "mail?linked=mail"
	} else if res.Purpose == "planner" {
		dest = home + "planner?linked=planner"
	}
	return f.redirect(dest)
}

// ---------- HIBP ----------

func (f *Features) HibpRange(ctx context.Context, req api.HibpRangeRequestObject) (api.HibpRangeResponseObject, error) {
	body, err := f.HIBP.Range(ctx, req.Prefix)
	switch {
	case errors.Is(err, hibp.ErrPrefix):
		return nil, problem.ErrBadRequest
	case err != nil:
		return nil, problem.Err(http.StatusBadGateway, "upstream_unavailable", "Password breach check is unavailable")
	}
	return api.HibpRange200TextResponse(body), nil
}

func itoa(n int) string { return string(appendInt(nil, n)) }

func appendInt(b []byte, n int) []byte {
	if n == 0 {
		return append(b, '0')
	}
	var tmp [20]byte
	i := len(tmp)
	for n > 0 {
		i--
		tmp[i] = byte('0' + n%10)
		n /= 10
	}
	return append(b, tmp[i:]...)
}

var _ = openapi_types.UUID{}

// ---------- vault attachments (VLT-06) ----------

// PutVaultAttachment stores one encrypted attachment.
func (f *Features) PutVaultAttachment(ctx context.Context, req api.PutVaultAttachmentRequestObject) (api.PutVaultAttachmentResponseObject, error) {
	data, err := io.ReadAll(io.LimitReader(req.Body, vaultsvc.MaxAttachmentBytes+1))
	if err != nil {
		return nil, problem.ErrBadRequest
	}
	if err := f.Vault.PutAttachment(ctx, req.Id.String(), data); err != nil {
		if errors.Is(err, vaultsvc.ErrAttachmentTooLarge) {
			return nil, problem.ErrTooLarge
		}
		return nil, vaultErr(err)
	}
	return api.PutVaultAttachment204Response{}, nil
}

// GetVaultAttachment returns the ciphertext.
func (f *Features) GetVaultAttachment(ctx context.Context, req api.GetVaultAttachmentRequestObject) (api.GetVaultAttachmentResponseObject, error) {
	b, err := f.Vault.GetAttachment(ctx, req.Id.String())
	if err != nil {
		if errors.Is(err, drive.ErrNotFound) {
			return nil, problem.ErrNotFound
		}
		return nil, vaultErr(err)
	}
	return api.GetVaultAttachment200ApplicationoctetStreamResponse{Body: bytes.NewReader(b), ContentLength: int64(len(b))}, nil
}

// DeleteVaultAttachment removes it.
func (f *Features) DeleteVaultAttachment(ctx context.Context, req api.DeleteVaultAttachmentRequestObject) (api.DeleteVaultAttachmentResponseObject, error) {
	if err := f.Vault.DeleteAttachment(ctx, req.Id.String()); err != nil {
		return nil, vaultErr(err)
	}
	return api.DeleteVaultAttachment204Response{}, nil
}

// ListVaultAttachments lists stored attachment ids.
func (f *Features) ListVaultAttachments(ctx context.Context, _ api.ListVaultAttachmentsRequestObject) (api.ListVaultAttachmentsResponseObject, error) {
	ids, err := f.Vault.ListAttachments(ctx)
	if err != nil {
		return nil, vaultErr(err)
	}
	return api.ListVaultAttachments200JSONResponse{Ids: ids}, nil
}

// CalendarHook is POST /hooks/calendar: Google Calendar push notifications, authenticated by the channel id and secret token.
func (f *Features) CalendarHook() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.Cal == nil || !f.Cal.Accept(r.Context(), r.Header.Get("X-Goog-Channel-ID"), r.Header.Get("X-Goog-Channel-Token"), r.Header.Get("X-Goog-Resource-State")) {
			problem.Write(w, r, http.StatusUnauthorized, problem.CodeUnauthenticated, "Unauthorized")
			return
		}
		w.WriteHeader(http.StatusNoContent)
	})
}

// PlannerWatch is POST /v1/planner/watch: (re)registers the Calendar push channel; idempotent.
func (f *Features) PlannerWatch() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.Cal == nil {
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
			return
		}
		if err := f.Cal.Ensure(r.Context()); err != nil {
			problem.Write(w, r, http.StatusBadGateway, "upstream_failed", "Calendar push could not be registered")
			return
		}
		w.WriteHeader(http.StatusNoContent)
	})
}
