package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/netip"
	"net/url"
	"strings"
	"time"

	"golang.org/x/oauth2"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/aiquota"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/aix"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/cfx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/config"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/drive"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/events"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/exnessacct"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/fxrate"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/gapi"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/ghx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/googleauth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/hibp"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/integrations"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/mailx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/mcptoken"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/monitor"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/objstore"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/outlookx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/planner"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/r2x"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/revenue"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sftpx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/status"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/vaultsvc"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/webworkspace"
)

// Options override external endpoints (tests and local development).
type Options struct {
	HTTPClient     *http.Client
	DriveEndpoint  string
	GoogleEndpoint *oauth2.Endpoint
	RevokeURL      string
	Verifier       googleauth.IDTokenVerifier
	R2             objstore.Store
	HIBPBase       string
	// SSHPolicy controls which addresses terminals may reach (tests allow loopback).
	SSHPolicy sshx.DialPolicy
	// PublicHTTP overrides the client for push services and RDAP (tests).
	PublicHTTP *http.Client
	// FXHTTP overrides the client for the public exchange rate sources (tests stay offline).
	FXHTTP *http.Client
	// MonitorEvery overrides the 30 s collection interval (tests and the e2e server).
	MonitorEvery time.Duration
	// MidtransBase replaces both Midtrans API hosts (tests and the e2e server).
	MidtransBase string
	// CloudflareBase replaces the Cloudflare API base (tests and the e2e server).
	CloudflareBase string
	// GitHubBase replaces the GitHub API base (tests and the e2e server).
	GitHubBase string
	// R2ObjectsEndpoint replaces https://<account>.r2.cloudflarestorage.com (tests and the e2e server).
	R2ObjectsEndpoint string
	// GoogleAPIBase replaces the Calendar/Tasks/Drive/Gmail/People API hosts (tests and the e2e server): the fake serves all of them.
	GoogleAPIBase string
	// AIQuotaEndpoints replaces upstream AI subscription quota endpoints (tests and the e2e server).
	AIQuotaEndpoints *aiquota.Endpoints
	// TradingEngineURL overrides NYX_TRADING_ENGINE_URL (tests).
	TradingEngineURL string
}

// Wired is the assembled gateway.
type Wired struct {
	V1                 http.Handler
	WS                 http.Handler
	TradingWS          http.Handler
	TradingChat        http.Handler
	TradingSvc         *tradingx.Service
	TradingEgressProxy *tradingx.ConnectProxy
	SSH                *sshx.Manager
	Mon                *monitor.Service
	Up                 *monitor.Uptime
	Bak                *monitor.Backups
	Dom                *monitor.Domains
	Notif              *monitor.Notifier
	Conns              *sftpx.Manager
	Xfer               *sftpx.Engine
	Fwds               *sftpx.Forwards
	Rev                *revenue.Service
	Hooks              http.Handler
	AI                 http.Handler
	AISvc              *aix.Service
	AIQuotaSvc         *aiquota.Service
	CF                 http.Handler
	GAPI               http.Handler
	GAPISvc            *gapi.Service
	Remind             *planner.Reminders
	Mail               http.Handler
	MailSvc            *mailx.Service
	OutlookSvc         *outlookx.Service
	WA                 http.Handler
	WASvc              *wax.Service
	Hermes             http.Handler
	HermesSvc          *hermesx.Service
	GH                 http.Handler
	GHSvc              *ghx.Service
	SSHStream          http.Handler
	MonFollow          http.Handler
	Extra              map[string]http.Handler
	Events             http.Handler
	CFSvc              *cfx.Service
	Fwd                http.Handler
	Auth               *auth.Service
	Features           *Features
	Sched              *vaultsvc.Scheduler
	Sessions           *auth.Sessions
	Flusher            *audit.Flusher
	St                 *store.Store
	ints               *integrations.Service
	vault              *vaultsvc.Service
	log                *slog.Logger
}

// NewTradingEgressServer builds the internal HTTP CONNECT server for trading-engine egress (ADR-0018 Option A).
func (w *Wired) NewTradingEgressServer(addr string) *http.Server {
	return tradingx.NewConnectProxyServer(addr, w.TradingEgressProxy)
}

// googleDrive builds Drive clients from the stored refresh token and reports revoked grants.
type googleDrive struct {
	ints     *integrations.Service
	flow     *googleauth.Flow
	endpoint string
}

func (g *googleDrive) Drive(ctx context.Context) (drive.Client, error) {
	if g.flow == nil {
		return nil, vaultsvcNotLinked
	}
	rec, err := g.ints.ByProvider(ctx, integrations.ProviderGoogle)
	if err != nil {
		return nil, err
	}
	if rec == nil || rec.Status == integrations.StatusRevoked {
		return nil, vaultsvcNotLinked
	}
	secret, err := g.ints.Secret(ctx, rec.ID)
	if err != nil {
		return nil, err
	}
	var t struct {
		RefreshToken string `json:"refresh_token"`
	}
	if err := json.Unmarshal(secret, &t); err != nil || t.RefreshToken == "" {
		return nil, vaultsvcNotLinked
	}
	return drive.New(ctx, g.flow.Client(ctx, t.RefreshToken), g.endpoint)
}

func (g *googleDrive) MarkRevoked(ctx context.Context) {
	if rec, err := g.ints.ByProvider(ctx, integrations.ProviderGoogle); err == nil && rec != nil {
		_ = g.ints.SetStatus(ctx, rec.ID, integrations.StatusRevoked)
	}
}

var vaultsvcNotLinked = vaultsvc.ErrNotLinked

type googleLink struct{ ints *integrations.Service }

func (g googleLink) Linked(ctx context.Context) bool {
	rec, err := g.ints.ByProvider(ctx, integrations.ProviderGoogle)
	return err == nil && rec != nil && rec.Status == integrations.StatusOK
}

type vaultInfo struct{ v *vaultsvc.Service }

func (v vaultInfo) Initialized(ctx context.Context) bool { return v.v.Initialized(ctx) }

// Build assembles every service from configuration.
func Build(ctx context.Context, cfg *config.Config, st *store.Store, log *slog.Logger, opt Options) (*Wired, error) {
	hc := opt.HTTPClient
	if hc == nil {
		hc = egress.NewPolicy(egress.DefaultHosts...).Client(15 * time.Second)
	}
	tokens, err := auth.NewTokens(cfg.KEK)
	if err != nil {
		return nil, err
	}
	env, err := crypto.NewEnvelope(cfg.KEK)
	if err != nil {
		return nil, err
	}
	passkeys, err := auth.NewPasskeys(st, cfg.RPID, cfg.AppOrigin.String(), cfg.AllowedEmail)
	if err != nil {
		return nil, err
	}
	rec := audit.New(st, log)
	ints := integrations.New(st, env)

	var flow, flowA *googleauth.Flow
	var pushVerifier googleauth.IDTokenVerifier
	if cfg.GoogleConfigured() {
		verifier := opt.Verifier
		if verifier == nil {
			if verifier, err = googleauth.NewGoogleVerifier(ctx, hc); err != nil {
				return nil, err
			}
		}
		pushVerifier = verifier
		flow = googleauth.New(googleauth.Config{
			ClientID: cfg.GoogleClientID, ClientSecret: cfg.GoogleSecret,
			RedirectURL:  cfg.AppOrigin.String() + "/v1/integrations/google/callback",
			AllowedEmail: cfg.AllowedEmail, Endpoint: opt.GoogleEndpoint, RevokeURL: opt.RevokeURL,
		}, hc, verifier)
		if cfg.GoogleAConfigured() {
			flowA = googleauth.New(googleauth.Config{
				ClientID: cfg.GoogleClientIDA, ClientSecret: cfg.GoogleSecretA,
				RedirectURL:  cfg.AppOrigin.String() + "/v1/integrations/google/callback",
				AllowedEmail: cfg.AllowedEmail, Endpoint: opt.GoogleEndpoint, RevokeURL: opt.RevokeURL,
			}, hc, verifier)
		}
	}

	r2 := opt.R2
	if r2 == nil && cfg.R2Configured() {
		r2 = objstore.NewS3(objstore.Config{
			Endpoint: cfg.R2.Endpoint, Bucket: cfg.R2.Bucket, AccessKeyID: cfg.R2.AccessKeyID, SecretAccessKey: cfg.R2.SecretAccessKey,
		}, hc)
	}
	vs := vaultsvc.New(&googleDrive{ints: ints, flow: flow, endpoint: opt.DriveEndpoint}, r2, st)
	sched := vaultsvc.NewScheduler(vs, log)

	svc := &auth.Service{
		Cfg:      cfg,
		Access:   auth.NewAccessVerifier(cfg.AccessTeamDomain, cfg.AccessAUD, cfg.AllowedEmail, hc),
		Tokens:   tokens,
		Sessions: auth.NewSessions(st, tokens),
		Passkeys: passkeys,
		Lockout:  auth.NewLockout(st),
		Audit:    rec,
		Log:      log,
		Vault:    vaultInfo{vs},
		Google:   googleLink{ints},
		Escrow:   ints,
	}
	hibpBase := opt.HIBPBase
	if hibpBase == "" {
		hibpBase = hibp.BaseURL
	}
	src := &googleDrive{ints: ints, flow: flow, endpoint: opt.DriveEndpoint}
	sinks := []audit.Sink{audit.DriveSink{Client: src.Drive}}
	if r2 != nil {
		sinks = append(sinks, audit.R2Sink{Store: r2})
	}
	flusher := audit.NewFlusher(st, log, sinks...)
	stat := status.New(cfg.Version, cfg.Build, statusChecks(cfg, st, ints, vs, flusher)...)

	feat := &Features{
		Auth: svc, Vault: vs, Sched: sched, Ints: ints, Google: flow, GoogleA: flowA, HIBP: hibp.New(hibpBase, hc), Audit: rec, Flush: flusher,
		St: st, Status: stat, Log: log, AppOrigin: cfg.AppOrigin, APIOrigin: cfg.APIOrigin,
	}
	feat.ExnessAcct = exnessacct.New(st.DB, env)
	feat.MCPTokens = mcptoken.New(st.DB)
	mgr := sshx.NewManager(log)
	mgr.Policy = opt.SSHPolicy
	mgr.Recordings, mgr.Env = r2, env
	if r2 == nil { // avoid a typed-nil interface
		mgr.Recordings = nil
	}
	mgr.OnLog = feat.LogSSH
	feat.SSH = mgr
	// Destinations the user does not control (push services, RDAP registries): any public host, never private addresses.
	pub := opt.PublicHTTP
	if pub == nil {
		pub = egress.NewPolicy("*").Client(15 * time.Second)
	}
	notif := monitor.NewNotifier(st.DB, env, log, pub, "mailto:"+cfg.AllowedEmail)
	mon := monitor.New(st.DB, env, mgr, notif, log)
	if opt.MonitorEvery > 0 {
		mon.Light = opt.MonitorEvery
	}
	up := monitor.NewUptime(st.DB, notif)
	up.AllowLoopback = opt.SSHPolicy.AllowLoopback
	doms := monitor.NewDomains(st.DB, pub, notif)
	var bak *monitor.Backups
	if r2 != nil {
		bak = monitor.NewBackups(st.DB, r2, notif)
	}
	feat.Mon, feat.Up, feat.Bak, feat.Dom, feat.Notif = mon, up, bak, doms, notif
	conns := sftpx.NewManager(mgr)
	xfer := sftpx.NewEngine(conns, r2)
	fwds := sftpx.NewForwards(st.DB, env, mgr, log)
	feat.Conns, feat.Xfer, feat.Fwds = conns, xfer, fwds
	rev := revenue.New(st.DB, env, pub, log)
	rev.Now = feat.clock
	if opt.MidtransBase != "" {
		rev.BaseProduction, rev.BaseSandbox = opt.MidtransBase, opt.MidtransBase
	}
	feat.Rev = rev
	aiPub := egress.NewPolicy("*").Client(3 * time.Minute)
	aiPriv := egress.NewPolicy("*").AllowPrivateDestinations().Client(3 * time.Minute)
	if opt.PublicHTTP != nil {
		aiPub, aiPriv = opt.PublicHTTP, opt.PublicHTTP
	}
	feat.AI = aix.New(st.DB, env, aiPub, aiPriv)
	cf := cfx.New(st.DB, env, pub, log)
	if opt.CloudflareBase != "" {
		cf.Base = opt.CloudflareBase
	}
	feat.CF = cf
	r2s := r2x.New(st.DB, env, pub)
	if opt.R2ObjectsEndpoint != "" {
		r2s.EndpointOverride = opt.R2ObjectsEndpoint
	}
	feat.R2 = r2s
	gapiSvc := gapi.New(ints, flow, flowA)
	if opt.GoogleAPIBase != "" {
		b := opt.GoogleAPIBase
		gapiSvc.Bases = map[string]string{gapi.Calendar: b + "/calendar/v3", gapi.Tasks: b + "/tasks/v1", gapi.Drive: b + "/gdrive/drive/v3", gapi.Upload: b + "/gdrive/upload/drive/v3", gapi.Gmail: b + "/gmail/v1", gapi.People: b + "/people/v1"}
	}
	feat.GAPI = gapiSvc
	am := newAlertMailer(ints, gapiSvc, cfg.AllowedEmail)
	am.db = st.DB
	notif.Email = am
	remind := planner.New(st.DB, gapiSvc, notif)
	mailSvc := mailx.New(st.DB, env, gapiSvc, notif, ints)
	msHTTP := egress.NewPolicy("login.microsoftonline.com", "graph.microsoft.com").Client(25 * time.Second)
	if opt.PublicHTTP != nil {
		msHTTP = opt.PublicHTTP
	}
	outlookSvc := outlookx.New(st.DB, env, ints, msHTTP, strings.TrimRight(cfg.AppOrigin.String(), "/")+"/v1/integrations/microsoft/callback")
	outlookSvc.EnvClientID = cfg.MicrosoftClientID
	outlookSvc.EnvClientSecret = cfg.MicrosoftSecret
	outlookSvc.EnvTenant = cfg.MicrosoftTenant
	mailSvc.Outlook = outlookSvc
	feat.Mail, feat.Outlook, feat.Pub = mailSvc, outlookSvc, pub
	if cfg.GmailPubSubTopic != "" && cfg.PubSubSAEmail != "" && pushVerifier != nil {
		mailSvc.Topic = cfg.GmailPubSubTopic
		apiBase := cfg.APIOrigin
		if apiBase == nil {
			apiBase = cfg.AppOrigin
		}
		feat.GmailPush = &GmailPushVerifier{Verify: pushVerifier.Verify, Audience: strings.TrimRight(apiBase.String(), "/") + "/hooks/gmail", Email: cfg.PubSubSAEmail}
	}
	hub := events.New()
	waPub := egress.NewPolicy("*").Client(60 * time.Second)
	waPriv := egress.NewPolicy("*").AllowPrivateDestinations().Client(60 * time.Second)
	if opt.PublicHTTP != nil {
		waPub, waPriv = opt.PublicHTTP, opt.PublicHTTP
	}
	waSvc := wax.New(st.DB, env, waPub, waPriv, hub)
	feat.WA, feat.Hub = waSvc, hub
	hermesPub := egress.NewPolicy("*").Client(15 * time.Minute)
	hermesPriv := egress.NewPolicy("*").AllowPrivateDestinations().Client(15 * time.Minute)
	if opt.PublicHTTP != nil {
		hermesPub, hermesPriv = opt.PublicHTTP, opt.PublicHTTP
	}
	hermesSvc := hermesx.New(st.DB, env, hermesPub, hermesPriv)
	hermesSvc.WorkerContext = ctx
	for _, p := range cfg.HermesProfiles {
		if err := hermesSvc.ProvisionProfile(ctx, hermesx.Spec{
			Name: p.Name, Slug: p.Slug, BaseURL: p.BaseURL, APIKey: p.APIKey, DefaultModel: p.Model,
		}); err != nil {
			return nil, fmt.Errorf("configure Hermes profile %s: %w", p.Slug, err)
		}
	}
	feat.Hermes = hermesSvc
	calw := planner.NewWatch(st.DB, gapiSvc, hub, func() string { return strings.TrimRight(feat.webhookBase().String(), "/") + "/hooks/calendar" })
	feat.Cal = calw
	stat.Add(status.Check{ID: "whatsapp", Run: func(ctx context.Context) (string, string) {
		info, err := waSvc.Info(ctx)
		if err != nil {
			return status.Down, "check failed"
		}
		if !info.Connected {
			return status.Unconfigured, "not connected"
		}
		code, body, _, err := waSvc.Proxy(ctx, http.MethodGet, "/api/sessions", "", nil, "")
		if err != nil || code != http.StatusOK {
			return status.Down, "OpenWA unreachable"
		}
		var list []struct{ Status string }
		if json.Unmarshal(body, &list) != nil {
			var wrapped struct{ Data []struct{ Status string } }
			_ = json.Unmarshal(body, &wrapped)
			list = wrapped.Data
		}
		for _, x := range list {
			switch strings.ToLower(x.Status) {
			case "ready", "connected", "authenticated", "working", "open", "online", "stopped":
			default:
				return status.Degraded, "a session needs attention"
			}
		}
		return status.OK, "connected"
	}})
	stat.Add(status.Check{ID: "hermes", Run: func(ctx context.Context) (string, string) {
		total, healthy, err := hermesSvc.HealthSummary(ctx)
		switch {
		case err != nil:
			return status.Down, "check failed"
		case total == 0:
			return status.Unconfigured, "no profiles configured"
		case healthy == 0:
			return status.Down, "all profiles unreachable"
		case healthy < total:
			return status.Degraded, "some profiles unreachable"
		}
		return status.OK, "connected"
	}})
	ghAPI := egress.NewPolicy("api.github.com").Client(30 * time.Second)
	ghPub := egress.NewPolicy("*").Client(30 * time.Second)
	if opt.PublicHTTP != nil {
		ghAPI, ghPub = opt.PublicHTTP, opt.PublicHTTP
	}
	ghSvc := ghx.New(st.DB, env, ghAPI, ghPub, hub, log)
	if opt.GitHubBase != "" {
		ghSvc.Base, ghSvc.InsecureLogURLs = opt.GitHubBase, true
	}
	feat.GH = ghSvc
	aiQuotaHTTP := egress.NewPolicy(aiquota.AllowedEgressHosts...).Client(25 * time.Second)
	if opt.PublicHTTP != nil {
		aiQuotaHTTP = opt.PublicHTTP
	}
	aiQuotaSvc := aiquota.New(st.DB, env, aiQuotaHTTP, hub, log)
	aiQuotaSvc.AntigravityClientID = cfg.AntigravityOAuthClientID
	aiQuotaSvc.AntigravityClientSecret = cfg.AntigravityOAuthClientSecret
	if opt.AIQuotaEndpoints != nil {
		aiQuotaSvc.Endpoints = *opt.AIQuotaEndpoints
	}
	feat.AIQuota = aiQuotaSvc
	hooks := http.NewServeMux()
	hooks.Handle("POST /hooks/midtrans", feat.MidtransHook())
	hooks.Handle("POST /hooks/wa", feat.WAHook())
	hooks.Handle("POST /hooks/github", feat.GHHook())
	hooks.Handle("POST /hooks/calendar", feat.CalendarHook())
	hooks.Handle("POST /hooks/gmail", feat.GmailHook())
	ws := &sshx.WSHandler{Mgr: mgr, SessionValid: svc.Sessions.Valid, OriginHosts: []string{cfg.AppOrigin.Host}}

	// Trading Engine proxy + allowlisted HTTP CONNECT egress proxy (ADR-0018 Option A).
	egressHosts := append([]string{}, cfg.TradingEgressHosts...)
	for _, p := range cfg.HermesProfiles {
		if p.BaseURL != "" {
			egressHosts = append(egressHosts, p.BaseURL)
		}
	}
	tradingEgress := tradingx.NewConnectProxy(log, egressHosts...)
	if cfg.TradingProxyToken != "" {
		tradingEgress.SetProxyToken(cfg.TradingProxyToken)
	}
	tradingEgress.SetInternalHandler(feat.TradingInternalAIHandler())

	tradingURL := opt.TradingEngineURL
	if tradingURL == "" {
		tradingURL = cfg.TradingEngineURL
	}
	var (
		tradingSvc  *tradingx.Service
		tradingWS   http.Handler
		tradingChat http.Handler
	)
	if tradingURL != "" {
		if u, uerr := url.Parse(tradingURL); uerr == nil && u.Hostname() != "" {
			host := u.Hostname()
			isLoopback := strings.EqualFold(host, "localhost")
			if ip, perr := netip.ParseAddr(host); perr == nil && ip.IsLoopback() {
				isLoopback = true
			}
			if !isLoopback {
				tradingEgress.SetAllowedPeerHost(host)
			}
		}
		tClient := egress.NewPolicy("*").AllowPrivateDestinations().Client(30 * time.Second)
		if opt.PublicHTTP != nil {
			tClient = opt.PublicHTTP
		}
		var terr error
		tradingSvc, terr = tradingx.NewService(tradingURL, tClient)
		if terr != nil {
			return nil, fmt.Errorf("configure trading engine proxy: %w", terr)
		}
		feat.Trading = tradingSvc
		tradingWS = svc.AccessGate(&tradingx.WSHandler{
			Svc:          tradingSvc,
			SessionValid: svc.Sessions.Valid,
			// Extra origins keep their scheme, so the WebSocket check requires https for them.
			OriginHosts: append([]string{cfg.AppOrigin.Host}, cfg.ExtraOrigins...),
		})
		tradingChat = svc.AccessGate(svc.SessionGate(tradingSvc.ChatStreamHandler()))
	}
	stat.Add(status.Check{ID: "trading", Run: func(ctx context.Context) (string, string) {
		if tradingSvc == nil {
			return status.Unconfigured, "not configured"
		}
		if err := tradingSvc.Health(ctx); err != nil {
			return status.Down, "trading engine unreachable"
		}
		return status.OK, "connected"
	}})

	v1, err := NewV1(svc, feat, log)
	if err != nil {
		return nil, err
	}
	cfH := svc.AccessGate(svc.SessionGate(feat.CFHandler()))
	gapiH := svc.AccessGate(svc.SessionGate(feat.GoogleAPIHandler()))
	mailH := svc.AccessGate(svc.SessionGate(feat.MailHandler()))
	waH := svc.AccessGate(svc.SessionGate(feat.WAHandler()))
	ghH := svc.AccessGate(svc.SessionGate(feat.GHHandler()))
	aiQuotaH := svc.AccessGate(svc.SessionGate(feat.AIQuotaHandler()))
	tradingAIH := svc.AccessGate(svc.SessionGate(feat.TradingAIHandler()))
	tradingAutopilotH := svc.AccessGate(svc.SessionGate(feat.TradingAutopilotHandler()))
	tradingInstrumentH := svc.AccessGate(svc.SessionGate(feat.TradingInstrumentHandler()))
	tradingKillSwitchResetH := svc.AccessGate(svc.SessionGate(feat.TradingKillSwitchResetHandler()))
	tradingIndicatorSettingsH := svc.AccessGate(svc.SessionGate(feat.TradingIndicatorSettingsHandler()))
	tradingStrategiesH := svc.AccessGate(svc.SessionGate(feat.TradingStrategiesHandler()))
	tradingPythonBotsH := svc.AccessGate(svc.SessionGate(feat.TradingPythonBotsHandler()))
	tradingOrderBookH := svc.AccessGate(svc.SessionGate(feat.TradingOrderBookHandler()))
	tradingPerformanceH := svc.AccessGate(svc.SessionGate(feat.TradingPerformanceHandler()))
	tradingBacktestH := svc.AccessGate(svc.SessionGate(feat.TradingBacktestHandler()))
	tradingSeasonH := svc.AccessGate(svc.SessionGate(feat.TradingSeasonHandler()))
	tradingRatchetPermissionH := svc.AccessGate(svc.SessionGate(feat.TradingRatchetPermissionHandler()))
	tradingNotifH := svc.AccessGate(svc.SessionGate(feat.TradingNotificationsHandler()))
	tradingEventsH := svc.AccessGate(svc.SessionGate(feat.TradingEventsHandler()))
	tradingAccountsH := svc.AccessGate(svc.SessionGate(feat.TradingAccountsHandler()))
	tradingResearchH := svc.AccessGate(svc.SessionGate(feat.TradingResearchHandler()))
	// FX rates (USD/IDR and crosses) refreshed in the background. The broker quote comes from the trading engine
	// (read-only GET /v1/trading/quote?symbol=USDIDR). While the engine lacks that endpoint the provider reports
	// ErrNotAvailable and the service uses Frankfurter / open.er-api.
	fxHTTP := opt.FXHTTP
	if fxHTTP == nil {
		fxHTTP = egress.NewPolicy(fxrate.AllowedEgressHosts...).Client(10 * time.Second)
	}
	fxSvc := fxrate.New(st.DB, fxHTTP, log, fxrate.IntervalFromEnv())
	if tradingSvc != nil {
		fxSvc.SetBroker(fxrate.NewEngineQuoteProvider(tradingSvc))
	}
	go fxSvc.Run(ctx)
	feat.TradingFX = fxSvc
	tradingFxH := svc.AccessGate(svc.SessionGate(fxSvc.Handler()))
	plannerWatchH := svc.AccessGate(svc.SessionGate(feat.PlannerWatch()))

	moduleMux := http.NewServeMux()
	moduleMux.Handle("/v1/cloudflare/", cfH)
	moduleMux.Handle("/v1/github/", ghH)
	moduleMux.Handle("/v1/ai-quotas/", aiQuotaH)
	moduleMux.Handle("/v1/mail/", mailH)
	moduleMux.Handle("/v1/google/", gapiH)
	moduleMux.Handle("/v1/wa/", waH)
	tradingAIRouterH := svc.AccessGate(svc.SessionGate(feat.TradingAIRouterHandler()))
	moduleMux.Handle("/v1/trading/ai-router/", tradingAIRouterH)
	moduleMux.Handle("/v1/trading/autopilot/", tradingAutopilotH)
	moduleMux.Handle("/v1/trading/instrument", tradingInstrumentH)
	moduleMux.Handle("/v1/trading/kill-switch/reset", tradingKillSwitchResetH)
	moduleMux.Handle("/v1/trading/indicator-settings", tradingIndicatorSettingsH)
	moduleMux.Handle("/v1/trading/strategies", tradingStrategiesH)
	moduleMux.Handle("/v1/trading/strategies/", tradingStrategiesH)
	moduleMux.Handle("/v1/trading/python-bots", tradingPythonBotsH)
	moduleMux.Handle("/v1/trading/python-bots/", tradingPythonBotsH)
	moduleMux.Handle("GET /v1/trading/fx", tradingFxH)
	moduleMux.Handle("/v1/trading/orderbook", tradingOrderBookH)
	moduleMux.Handle("/v1/trading/performance/", tradingPerformanceH)
	moduleMux.Handle("/v1/trading/backtest/", tradingBacktestH)
	moduleMux.Handle("/v1/trading/season/", tradingSeasonH)
	moduleMux.Handle("POST /v1/trading/positions/{id}/ratchet-permission", tradingRatchetPermissionH)
	moduleMux.Handle("/v1/trading/notifications/", tradingNotifH)
	moduleMux.Handle("/v1/trading/events", tradingEventsH)
	moduleMux.Handle("/v1/trading/events/", tradingEventsH)
	moduleMux.Handle("/v1/trading/accounts", tradingAccountsH)
	moduleMux.Handle("/v1/trading/accounts/", tradingAccountsH)
	moduleMux.Handle("/v1/trading/journal", tradingResearchH)
	moduleMux.Handle("/v1/trading/journal/", tradingResearchH)
	moduleMux.Handle("/v1/trading/hypotheses", tradingResearchH)
	moduleMux.Handle("/v1/trading/hypotheses/", tradingResearchH)
	moduleMux.Handle("/v1/trading/playbook", tradingResearchH)
	moduleMux.Handle("/v1/trading/playbook/", tradingResearchH)
	moduleMux.Handle("POST /v1/planner/watch", plannerWatchH)
	moduleMux.Handle("/v1/", v1)
	hermesSvc.Modules = feat.NewHermesModuleBridge(moduleMux)
	hermesSvc.OnModuleAction = func(actCtx context.Context, profileID string, req hermesx.ModuleActionRequest, res hermesx.ModuleActionResult, actErr error) {
		outcome := "success"
		if actErr != nil || !res.OK {
			outcome = "failure"
		}
		meta := map[string]string{"id": profileID, "module": req.Module, "action": req.Action}
		if p, ok := req.Params["path"].(string); ok && p != "" {
			meta["path"] = p
		}
		if m, ok := req.Params["method"].(string); ok && m != "" {
			meta["method"] = m
		}
		feat.record(actCtx, "hermes.module_action", outcome, meta)
	}

	return &Wired{V1: v1, WS: svc.AccessGate(ws), TradingWS: tradingWS, TradingChat: tradingChat, TradingSvc: tradingSvc, TradingEgressProxy: tradingEgress, SSH: mgr, Mon: mon, Up: up, Bak: bak, Dom: doms, Notif: notif, Conns: conns, Xfer: xfer, Fwds: fwds, Fwd: svc.AccessGate(fwds.HTTPProxy()), Rev: rev, Hooks: hooks, AI: svc.AccessGate(svc.SessionGate(feat.AIStream())), AISvc: feat.AI, AIQuotaSvc: aiQuotaSvc, CF: cfH, CFSvc: cf, GAPI: gapiH, GAPISvc: gapiSvc, Remind: remind, Mail: mailH, MailSvc: mailSvc, OutlookSvc: outlookSvc, WA: waH, WASvc: waSvc, Hermes: svc.AccessGate(svc.SessionGate(feat.HermesHandler())), HermesSvc: hermesSvc, GH: ghH, GHSvc: ghSvc, Extra: map[string]http.Handler{
		"/v1/auth/device/":                                   svc.AccessGate(svc.DeviceAuthHandler()),
		"/v1/ai-quotas/":                                     aiQuotaH,
		"/v1/trading/ai/":                                    tradingAIH,
		"/v1/trading/ai-router/":                             tradingAIRouterH,
		"/v1/trading/autopilot/":                             tradingAutopilotH,
		"/v1/trading/instrument":                             tradingInstrumentH,
		"/v1/trading/kill-switch/reset":                      tradingKillSwitchResetH,
		"/v1/trading/indicator-settings":                     tradingIndicatorSettingsH,
		"/v1/trading/strategies":                             tradingStrategiesH,
		"/v1/trading/strategies/":                            tradingStrategiesH,
		"/v1/trading/python-bots":                            tradingPythonBotsH,
		"/v1/trading/python-bots/":                           tradingPythonBotsH,
		"GET /v1/trading/fx":                                 tradingFxH,
		"/v1/trading/orderbook":                              tradingOrderBookH,
		"/v1/trading/performance/":                           tradingPerformanceH,
		"/v1/trading/backtest/":                              tradingBacktestH,
		"/v1/trading/season/":                                tradingSeasonH,
		"POST /v1/trading/positions/{id}/ratchet-permission": tradingRatchetPermissionH,
		"/v1/trading/notifications/":                         tradingNotifH,
		"/v1/trading/events":                                 tradingEventsH,
		"/v1/trading/events/":                                tradingEventsH,
		"/v1/trading/accounts":                               tradingAccountsH,
		"/v1/trading/accounts/":                              tradingAccountsH,
		"/v1/trading/journal":                                tradingResearchH,
		"/v1/trading/journal/":                               tradingResearchH,
		"/v1/trading/hypotheses":                             tradingResearchH,
		"/v1/trading/hypotheses/":                            tradingResearchH,
		"/v1/trading/playbook":                               tradingResearchH,
		"/v1/trading/playbook/":                              tradingResearchH,
		"/v1/public/trading/chart":                           feat.PublicTradingChartHandler(),
		"/v1/public/trading/board":                           feat.PublicTradingBoardHandler(),
		"/v1/trading/mcp/":                                   svc.AccessGate(svc.SessionGate(feat.TradingMCPAdminHandler())),
		MCPTradingPath:                                       feat.TradingMCPHandler(), // bearer token auth, deliberately outside Access/Session gates
		"POST /v1/planner/watch":                             plannerWatchH,
		"GET /v1/web/icon":                                   svc.AccessGate(svc.SessionGate(webworkspace.IconHandler())),
		"GET /v1/integrations/microsoft/callback":            svc.AccessGate(feat.MicrosoftOAuthCallback()),
	}, MonFollow: svc.AccessGate(svc.SessionGate(feat.MonitorLogFollow())), SSHStream: svc.AccessGate(svc.SessionGate(feat.SnippetStream())), Events: svc.AccessGate(svc.SessionGate(feat.EventsStream())), St: st, Auth: svc, Features: feat, Sched: sched, Sessions: svc.Sessions, Flusher: flusher, ints: ints, vault: vs, log: log}, nil
}

// statusChecks defines Settings → System status (blueprint §11.4). Details are generic by design.
func statusChecks(cfg *config.Config, st *store.Store, ints *integrations.Service, vs *vaultsvc.Service, fl *audit.Flusher) []status.Check {
	return []status.Check{
		{ID: "gateway", Run: func(context.Context) (string, string) { return status.OK, "v" + cfg.Version }},
		{ID: "sqlite", Run: func(ctx context.Context) (string, string) {
			if err := st.Ping(ctx); err != nil {
				return status.Down, "database unreachable"
			}
			return status.OK, ""
		}},
		{ID: "google", Run: func(ctx context.Context) (string, string) {
			rec, err := ints.ByProvider(ctx, integrations.ProviderGoogle)
			switch {
			case err != nil:
				return status.Down, "cannot read integrations"
			case rec == nil:
				return status.Unconfigured, "not linked"
			case rec.Status != integrations.StatusOK:
				return status.Down, "reconnect required"
			}
			return status.OK, rec.Account
		}},
		{ID: "drive", Run: func(ctx context.Context) (string, string) {
			switch err := vs.DriveReachable(ctx); {
			case err == nil:
				return status.OK, ""
			case errors.Is(err, vaultsvc.ErrNotLinked):
				return status.Unconfigured, "google not linked"
			case errors.Is(err, vaultsvc.ErrReconnect):
				return status.Down, "reconnect required"
			}
			return status.Down, "drive unreachable"
		}},
		{ID: "r2", Run: func(ctx context.Context) (string, string) {
			if !vs.R2Configured() {
				return status.Unconfigured, "not configured"
			}
			if err := vs.R2Ping(ctx); err != nil {
				return status.Down, "r2 unreachable"
			}
			return status.OK, ""
		}},
		{ID: "backup", Run: func(ctx context.Context) (string, string) {
			if !vs.R2Configured() {
				return status.Unconfigured, "r2 not configured"
			}
			if !vs.Initialized(ctx) {
				return status.Unconfigured, "no vault yet"
			}
			at := vs.LastBackupAt(ctx)
			switch {
			case at.IsZero():
				return status.Degraded, "no backup yet"
			case time.Since(at) > 36*time.Hour:
				return status.Degraded, "last backup older than 36 hours"
			}
			return status.OK, "last " + at.UTC().Format(time.RFC3339)
		}},
		{ID: "audit", Run: func(ctx context.Context) (string, string) {
			n, age, err := fl.Pending(ctx)
			switch {
			case err != nil:
				return status.Down, "cannot read audit queue"
			case n > 0 && age > 15*time.Minute:
				return status.Degraded, "audit log is not being flushed"
			}
			return status.OK, ""
		}},
	}
}

// Run starts the background jobs until ctx is cancelled: vault backup scheduler, audit flush (5 minutes),
// Google token check (6 hours) and refresh-token hash pruning (hourly). Blueprint §8.4.
func (w *Wired) Run(ctx context.Context) {
	go w.Sched.Run(ctx)
	go w.Rev.Run(ctx)
	go w.CFSvc.Run(ctx, w.Notif)
	go w.GHSvc.Run(ctx, w.Notif)
	go w.AIQuotaSvc.Run(ctx, w.Notif)
	go w.Remind.Run(ctx)
	go w.Features.Cal.Run(ctx)
	go w.Features.RunDeskEventsCleanup(ctx)
	go w.MailSvc.Run(ctx)
	go w.Flusher.Run(ctx, 5*time.Minute)
	go w.tokenCheckLoop(ctx, 6*time.Hour)
	w.Xfer.Start(ctx)
	go w.Conns.Run(ctx)
	w.Fwds.StartAuto(ctx)
	if err := w.Mon.Start(ctx); err != nil {
		w.log.Error("monitor start failed")
	}
	if err := w.Up.Start(ctx); err != nil {
		w.log.Error("uptime start failed")
	}
	if w.Bak != nil {
		go w.Bak.Run(ctx, 30*time.Minute)
	}
	go func() { // domain registration expiry + stale Hermes chat cleanup: daily
		t := time.NewTicker(24 * time.Hour)
		defer t.Stop()
		for {
			w.Dom.RefreshAll(ctx)
			w.Notif.Prune(ctx)
			if w.HermesSvc != nil {
				if _, err := w.HermesSvc.PruneConfiguredStaleSessions(ctx); err != nil {
					w.log.Error("hermes stale session prune failed", "err", err)
				}
			}
			select {
			case <-ctx.Done():
				return
			case <-t.C:
			}
		}
	}()
	go func() { // SSH history and recordings: 90 days (SSH-72)
		t := time.NewTicker(24 * time.Hour)
		defer t.Stop()
		for {
			w.pruneSSH(ctx)
			select {
			case <-ctx.Done():
				w.SSH.CloseAll()
				return
			case <-t.C:
			}
		}
	}()
	t := time.NewTicker(time.Hour)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			if err := w.Sessions.Prune(ctx); err != nil {
				w.log.Error("prune used refresh tokens failed", "err", err)
			}
		}
	}
}

// CheckTokens verifies the Google grant still works and updates the integration status (MAIL-06 pattern).
func (w *Wired) CheckTokens(ctx context.Context) {
	w.checkMailTokens(ctx)
	rec, err := w.ints.ByProvider(ctx, integrations.ProviderGoogle)
	if err != nil || rec == nil {
		return
	}
	switch err := w.vault.DriveReachable(ctx); {
	case err == nil:
		_ = w.ints.SetStatus(ctx, rec.ID, integrations.StatusOK)
	case errors.Is(err, vaultsvc.ErrReconnect):
		// DriveReachable already marked the integration revoked.
	default:
		w.log.Warn("google token check inconclusive") // transient errors must not flip the status
	}
}

func (w *Wired) tokenCheckLoop(ctx context.Context, every time.Duration) {
	t := time.NewTicker(every)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			w.CheckTokens(ctx)
		}
	}
}

const sshRetention = 90 * 24 * time.Hour

func (w *Wired) pruneSSH(ctx context.Context) {
	if _, err := w.St.PruneSSHLog(ctx, time.Now().Add(-sshRetention).Unix()); err != nil {
		w.log.Error("ssh log prune failed")
	}
	if _, err := w.SSH.PruneRecordings(ctx, sshRetention); err != nil {
		w.log.Error("recording prune failed")
	}
}

// checkMailTokens probes every Mail account (MAIL-06). A revoked grant flips the account to "expired" (the gapi call does that) and
// raises one banner-worthy notification; transient errors change nothing.
func (w *Wired) checkMailTokens(ctx context.Context) {
	all, err := w.ints.List(ctx)
	if err != nil {
		return
	}
	for _, a := range all {
		if a.Status != integrations.StatusOK {
			continue
		}
		switch a.Provider {
		case integrations.ProviderGmail:
			resp, err := w.GAPISvc.Do(ctx, gapi.Request{Account: a.ID, Product: gapi.Gmail, Method: "GET", Path: "/users/me/profile"})
			switch {
			case errors.Is(err, gapi.ErrReconnect):
				w.Notif.Notify(ctx, "mail.reconnect", "danger", "Reconnect "+a.Account, "Google no longer accepts the saved authorization for this Mail account.", "/mail")
			case err == nil && resp.Status == http.StatusOK:
				_ = w.ints.SetStatus(ctx, a.ID, integrations.StatusOK)
			}
		case integrations.ProviderOutlook:
			if w.OutlookSvc == nil {
				continue
			}
			_, err := w.OutlookSvc.Profile(ctx, a.ID)
			switch {
			case errors.Is(err, outlookx.ErrReconnect):
				w.Notif.Notify(ctx, "mail.reconnect", "danger", "Reconnect "+a.Account, "Microsoft no longer accepts the saved authorization for this Outlook account.", "/mail")
			case err == nil:
				_ = w.ints.SetStatus(ctx, a.ID, integrations.StatusOK)
			}
		}
	}
}
