package server

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"net/netip"
	"net/url"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/config"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/exnessacct"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/fxrate"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/status"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax"
)

// Options replaces outbound dependencies in tests.
type Options struct {
	HTTPClient *http.Client
	// PublicHTTP overrides the client for OpenWA, Hermes and the trading engine (tests).
	PublicHTTP *http.Client
	// FXHTTP overrides the client for the public exchange rate sources (tests stay offline).
	FXHTTP *http.Client
	// TradingEngineURL overrides NYX_TRADING_ENGINE_URL (tests).
	TradingEngineURL string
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
	svc := &auth.Service{
		Cfg:      cfg,
		Access:   auth.NewAccessVerifier(cfg.AccessTeamDomain, cfg.AccessAUD, cfg.AllowedEmail, hc),
		Tokens:   tokens,
		Sessions: auth.NewSessions(st, tokens),
		Passkeys: passkeys,
		Lockout:  auth.NewLockout(st),
		Audit:    rec,
		Log:      log,
	}
	stat := status.New(cfg.Version, cfg.Build, statusChecks(cfg, st)...)

	feat := &Features{Auth: svc, Audit: rec, St: st, Status: stat, Log: log, AppOrigin: cfg.AppOrigin}
	feat.ExnessAcct = exnessacct.New(st.DB, env)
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
	waH := svc.AccessGate(svc.SessionGate(feat.WAHandler()))
	tradingAIH := svc.AccessGate(svc.SessionGate(feat.TradingAIHandler()))
	tradingAutopilotH := svc.AccessGate(svc.SessionGate(feat.TradingAutopilotHandler()))
	tradingInstrumentH := svc.AccessGate(svc.SessionGate(feat.TradingInstrumentHandler()))
	tradingKillSwitchResetH := svc.AccessGate(svc.SessionGate(feat.TradingKillSwitchResetHandler()))
	tradingIndicatorSettingsH := svc.AccessGate(svc.SessionGate(feat.TradingIndicatorSettingsHandler()))
	tradingStrategiesH := svc.AccessGate(svc.SessionGate(feat.TradingStrategiesHandler()))
	tradingPythonBotsH := svc.AccessGate(svc.SessionGate(feat.TradingPythonBotsHandler()))
	tradingOrderBookH := svc.AccessGate(svc.SessionGate(feat.TradingOrderBookHandler()))
	tradingPerformanceH := svc.AccessGate(svc.SessionGate(feat.TradingPerformanceHandler()))
	tradingSeasonH := svc.AccessGate(svc.SessionGate(feat.TradingSeasonHandler()))
	tradingRatchetPermissionH := svc.AccessGate(svc.SessionGate(feat.TradingRatchetPermissionHandler()))
	tradingNotifH := svc.AccessGate(svc.SessionGate(feat.TradingNotificationsHandler()))
	tradingEventsH := svc.AccessGate(svc.SessionGate(feat.TradingEventsHandler()))
	tradingAccountsH := svc.AccessGate(svc.SessionGate(feat.TradingAccountsHandler()))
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
	tradingAIRouterH := svc.AccessGate(svc.SessionGate(feat.TradingAIRouterHandler()))

	return &Wired{V1: v1, TradingWS: tradingWS, TradingChat: tradingChat, TradingSvc: tradingSvc, TradingEgressProxy: tradingEgress, WA: waH, WASvc: waSvc, Hermes: svc.AccessGate(svc.SessionGate(feat.HermesHandler())), HermesSvc: hermesSvc, Extra: map[string]http.Handler{
		"/v1/auth/device/":                                   svc.AccessGate(svc.DeviceAuthHandler()),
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
		"/v1/trading/season/":                                tradingSeasonH,
		"POST /v1/trading/positions/{id}/ratchet-permission": tradingRatchetPermissionH,
		"/v1/trading/notifications/":                         tradingNotifH,
		"/v1/trading/events":                                 tradingEventsH,
		"/v1/trading/events/":                                tradingEventsH,
		"/v1/trading/accounts":                               tradingAccountsH,
		"/v1/trading/accounts/":                              tradingAccountsH,
		"/v1/public/trading/chart":                           feat.PublicTradingChartHandler(),
		"/v1/public/trading/board":                           feat.PublicTradingBoardHandler(),
	}, St: st, Auth: svc, Features: feat, Sessions: svc.Sessions, log: log}, nil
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

// Run starts the background jobs until ctx is cancelled: desk event cleanup and refresh-token hash pruning (hourly).
func (w *Wired) Run(ctx context.Context) {
	go w.Features.RunDeskEventsCleanup(ctx)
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
