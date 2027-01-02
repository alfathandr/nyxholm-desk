package server

import (
	"context"
	"fmt"
	"log/slog"
	"net/http"
	"net/netip"
	"slices"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/config"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/engines"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/exnessacct"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/fxrate"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/status"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax"
)

// Options replaces outbound dependencies in tests.
type Options struct {
	// PublicHTTP overrides the client for OpenWA, Hermes and the trading engine (tests).
	PublicHTTP *http.Client
	// FXHTTP overrides the client for the public exchange rate sources (tests stay offline).
	FXHTTP *http.Client
	// TradingEngineURL is one engine for every user (tests).
	TradingEngineURL string
	// PasswordCost makes password hashing cheap in tests (zero = auth.DefaultCost).
	PasswordCost auth.Cost
}

// Wired is the assembled gateway.
type Wired struct {
	V1                 http.Handler
	TradingWS          http.Handler
	TradingChat        http.Handler
	TradingSvc         *tradingx.Service
	TradingEgressProxy *tradingx.ConnectProxy
	WA                 http.Handler
	WASvc              *wax.Service
	Hermes             http.Handler
	HermesSvc          *hermesx.Service
	Extra              map[string]http.Handler
	Auth               *auth.Service
	Features           *Features
	Sessions           *auth.Sessions
	St                 *store.Store
	log                *slog.Logger
}

// NewTradingEgressServer builds the internal HTTP CONNECT server for trading-engine egress (ADR-0018 Option A).
func (w *Wired) NewTradingEgressServer(addr string) *http.Server {
	return tradingx.NewConnectProxyServer(addr, w.TradingEgressProxy)
}

// Build assembles every service from configuration.
func Build(ctx context.Context, cfg *config.Config, st *store.Store, log *slog.Logger, opt Options) (*Wired, error) {
	env, err := crypto.NewEnvelope(cfg.KEK)
	if err != nil {
		return nil, err
	}
	rec := audit.New(st, log)
	svc, err := auth.NewService(cfg, st, rec, log, opt.PasswordCost)
	if err != nil {
		return nil, err
	}
	stat := status.New(cfg.Version, cfg.Build, statusChecks(cfg, st)...)

	feat := &Features{Auth: svc, Audit: rec, St: st, Status: stat, Log: log, AppOrigin: cfg.AppOrigin}
	feat.ExnessAcct = exnessacct.New(st.DB, env)
	feat.ExnessAcct.RestrictDiscoveryHost = cfg.Env == config.EnvProd
	waPub := egress.NewPolicy("*").Client(60 * time.Second)
	waPriv := egress.NewPolicy("*").AllowPrivateDestinations().Client(60 * time.Second)
	if opt.PublicHTTP != nil {
		waPub, waPriv = opt.PublicHTTP, opt.PublicHTTP
	}
	waSvc := wax.New(st.DB, env, waPub, waPriv)
	feat.WA = waSvc
	hermesPub := egress.NewPolicy("*").Client(15 * time.Minute)
	hermesPriv := egress.NewPolicy("*").AllowPrivateDestinations().Client(15 * time.Minute)
	if opt.PublicHTTP != nil {
		hermesPub, hermesPriv = opt.PublicHTTP, opt.PublicHTTP
	}
	hermesSvc := hermesx.New(st.DB, env, hermesPub, hermesPriv)
	for _, p := range cfg.HermesProfiles {
		if err := hermesSvc.ProvisionProfile(ctx, hermesx.Spec{
			Name: p.Name, Slug: p.Slug, BaseURL: p.BaseURL, APIKey: p.APIKey, DefaultModel: p.Model,
		}); err != nil {
			return nil, fmt.Errorf("configure Hermes profile %s: %w", p.Slug, err)
		}
	}
	feat.Hermes = hermesSvc
	stat.Add(status.Check{ID: "whatsapp", Run: func(ctx context.Context) (string, string) {
		info, err := waSvc.Info(ctx)
		if err != nil {
			return status.Down, "check failed"
		}
		if !info.Connected {
			return status.Unconfigured, "not connected"
		}
		if info.Session == "" {
			return status.Degraded, "no session chosen"
		}
		list, err := waSvc.Sessions(ctx)
		if err != nil {
			return status.Down, "OpenWA unreachable"
		}
		if !slices.ContainsFunc(list, func(x wax.Session) bool { return x.ID == info.Session && x.Status == "connected" }) {
			return status.Degraded, "the session needs attention"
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
	// Trading Engine proxy + allowlisted HTTP CONNECT egress proxy (ADR-0018 Option A).
	egressHosts := append([]string{}, cfg.TradingEgressHosts...)
	for _, p := range cfg.HermesProfiles {
		if p.BaseURL != "" {
			egressHosts = append(egressHosts, p.BaseURL)
		}
	}
	tradingEgress := tradingx.NewConnectProxy(log, egressHosts...)
	tradingEgress.SetInternalHandler(feat.TradingInternalAIHandler())

	var (
		tradingSvc  *tradingx.Service
		tradingWS   http.Handler
		tradingChat http.Handler
	)
	tClient := egress.NewPolicy("*").AllowPrivateDestinations().Client(30 * time.Second)
	if opt.PublicHTTP != nil {
		tClient = opt.PublicHTTP
	}
	switch {
	case opt.TradingEngineURL != "":
		if tradingSvc, err = tradingx.NewService(opt.TradingEngineURL, tClient); err != nil {
			return nil, fmt.Errorf("configure trading engine proxy: %w", err)
		}
	case cfg.EnginesHost != "":
		reg, err := engines.New(st.DB, engines.Config{
			KEK: cfg.KEK, Host: cfg.EnginesHost, ProvisionURL: cfg.EnginesDatabaseURL, SupervisorToken: cfg.EnginesToken,
		}, log)
		if err != nil {
			return nil, err
		}
		ip, perr := netip.ParseAddr(cfg.EnginesHost)
		if !strings.EqualFold(cfg.EnginesHost, "localhost") && (perr != nil || !ip.IsLoopback()) {
			tradingEgress.SetAllowedPeerHost(cfg.EnginesHost)
		}
		tradingEgress.SetIdentify(reg.Identify)
		tradingEgress.SetIdentifyEngine(reg.IdentifyEngine)
		tradingEgress.SetSupervisorHandler(reg)
		reg.OnRemoved = tradingEgress.Forget
		svc.HasEngine = func(ctx context.Context, u *db.User) (bool, error) {
			if u != nil && u.Role == string(api.Admin) && !u.DisabledAt.Valid {
				return true, nil
			}
			return reg.HasAccount(ctx, u.ID)
		}
		feat.Engines = reg
		tradingSvc = tradingx.NewRoutedService(reg.Target, tClient)
	}
	if tradingSvc != nil {
		feat.Trading = tradingSvc
		svc.AccessChanged = feat.stopRevokedBotsNow
		tradingWS = &tradingx.WSHandler{ // the one-time ticket stands in for the bearer token
			Svc:          tradingSvc,
			SessionValid: svc.Sessions.Valid,
			// Extra origins keep their scheme, so the WebSocket check requires https for them.
			OriginHosts: append([]string{cfg.AppOrigin.Host}, cfg.ExtraOrigins...),
		}
		if tradingChat, err = feat.guard("POST /v1/trading/chat/stream", tradingSvc.ChatStreamHandler()); err != nil {
			return nil, err
		}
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

	svc.WhatsAppReady, svc.SendWhatsApp, svc.PhoneChanged = feat.waReady, feat.sendWhatsApp, feat.phoneChanged

	v1, err := NewV1(svc, feat, log)
	if err != nil {
		return nil, err
	}
	// FX rates (USD/IDR and crosses) refreshed in the background. The broker quote comes from the trading engine
	// (read-only GET /v1/trading/quote?symbol=USDIDR). While the engine lacks that endpoint the provider reports
	// ErrNotAvailable and the service uses Frankfurter / open.er-api.
	fxHTTP := opt.FXHTTP
	if fxHTTP == nil {
		fxHTTP = egress.NewPolicy(fxrate.AllowedEgressHosts...).Client(10 * time.Second)
	}
	fxSvc := fxrate.New(st.DB, fxHTTP, log, fxrate.IntervalFromEnv())
	if tradingSvc != nil {
		fxSvc.SetBroker(fxrate.NewEngineQuoteProvider(deskEngine{feat}))
	}
	go fxSvc.Run(ctx)
	feat.TradingFX = fxSvc

	bots, strategies := feat.TradingPythonBotsHandler(), feat.TradingStrategiesHandler()
	events, accounts := feat.TradingEventsHandler(), feat.TradingAccountsHandler()
	extra := map[string]http.Handler{
		"/v1/trading/ai/":                                    feat.TradingAIHandler(),
		"/v1/trading/ai-router/":                             feat.TradingAIRouterHandler(),
		"/v1/trading/autopilot/":                             feat.TradingAutopilotHandler(),
		"/v1/trading/instrument":                             feat.TradingInstrumentHandler(),
		"/v1/trading/kill-switch/reset":                      feat.TradingKillSwitchResetHandler(),
		"/v1/trading/indicator-settings":                     feat.TradingIndicatorSettingsHandler(),
		"/v1/trading/strategies":                             strategies,
		"/v1/trading/strategies/":                            strategies,
		"/v1/trading/python-bots":                            bots,
		"/v1/trading/python-bots/":                           bots,
		"GET /v1/trading/fx":                                 fxSvc.Handler(),
		"/v1/trading/orderbook":                              feat.TradingOrderBookHandler(),
		"/v1/trading/performance/":                           feat.TradingPerformanceHandler(),
		"POST /v1/trading/positions/{id}/ratchet-permission": feat.TradingRatchetPermissionHandler(),
		"/v1/trading/notifications/":                         feat.TradingNotificationsHandler(),
		"/v1/trading/events":                                 events,
		"/v1/trading/events/":                                events,
		"/v1/trading/events/settings":                        feat.TradingEventSettingsHandler(),
		"/v1/trading/accounts":                               accounts,
		"/v1/trading/accounts/":                              accounts,
		"GET /v1/users/trading":                              feat.UsersTradingHandler(),
		"GET /v1/system/health":                              feat.SystemHealthHandler(),
		"DELETE /v1/users/{id}":                              feat.DeleteUserHandler(),
		"POST /v1/users/{id}/bot-config/sync":                feat.UserBotConfigSyncHandler(),
		"/v1/users/{id}/trading/":                            feat.UserTradingHandler(),
		"/v1/public/trading/chart":                           feat.PublicTradingChartHandler(),
		"/v1/public/trading/board":                           feat.PublicTradingBoardHandler(),
	}
	for pattern, action := range forwarded {
		extra[pattern] = feat.forwardHandler(action)
	}
	for pattern, h := range extra {
		if extra[pattern], err = feat.guard(pattern, h); err != nil {
			return nil, err
		}
	}
	waH, err := feat.guard("/v1/wa/", feat.WAHandler())
	if err != nil {
		return nil, err
	}
	hermesH, err := feat.guard("/v1/hermes/", feat.HermesHandler())
	if err != nil {
		return nil, err
	}

	return &Wired{
		V1: v1, TradingWS: tradingWS, TradingChat: tradingChat, TradingSvc: tradingSvc, TradingEgressProxy: tradingEgress,
		WA: waH, WASvc: waSvc, Hermes: hermesH, HermesSvc: hermesSvc, Extra: extra,
		St: st, Auth: svc, Features: feat, Sessions: svc.Sessions, log: log,
	}, nil
}

// statusChecks defines the system status report. Details are generic by design.
func statusChecks(cfg *config.Config, st *store.Store) []status.Check {
	return []status.Check{
		{ID: "gateway", Run: func(context.Context) (string, string) { return status.OK, "v" + cfg.Version }},
		{ID: "database", Run: func(ctx context.Context) (string, string) {
			if err := st.Ping(ctx); err != nil {
				return status.Down, "database unreachable"
			}
			return status.OK, ""
		}},
	}
}

// Run starts the background jobs until ctx is cancelled: desk event cleanup, stopping bots a user may no longer use,
// and refresh-token hash pruning (hourly).
func (w *Wired) Run(ctx context.Context) {
	go w.Features.RunDeskEventsCleanup(ctx)
	go w.Features.RunBotAccess(ctx)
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
			if err := w.Auth.Users.Lockout.Prune(ctx); err != nil {
				w.log.Error("prune login attempts failed", "err", err)
			}
		}
	}
}
