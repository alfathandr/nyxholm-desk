// Command gateway is the Nyxholm API gateway (REST + WebSocket) for Nyxholm Desk.
package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/config"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpapi"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/logx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/server"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

func main() {
	if len(os.Args) > 1 && os.Args[1] == "healthcheck" { // distroless has no curl: used by the container HEALTHCHECK
		os.Exit(healthcheck())
	}
	if len(os.Args) > 1 && os.Args[1] == "admin" {
		if err := admin(os.Args[2:]); err != nil {
			fmt.Fprintln(os.Stderr, "gateway admin:", err)
			os.Exit(1)
		}
		return
	}
	if err := run(); err != nil {
		// Config errors name variables, never values, so printing them is safe.
		fmt.Fprintln(os.Stderr, "gateway: fatal:", err)
		os.Exit(1)
	}
}

func run() error {
	cfg, err := config.Load(config.OS())
	if err != nil {
		return fmt.Errorf("invalid configuration:\n%w", err) // fail closed (blueprint A02)
	}
	log := logx.New(os.Stdout, cfg.LogLevel)
	slog.SetDefault(log)

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	st, err := store.Open(ctx, cfg.DatabaseURL)
	if err != nil {
		return err
	}
	defer func() { _ = st.Close() }()

	wired, err := server.Build(ctx, cfg, st, log, server.Options{})
	if err != nil {
		return err
	}
	go wired.Run(ctx)

	srv := &http.Server{
		Addr:              cfg.HTTPAddr,
		Handler:           httpapi.NewRouter(httpapi.Deps{Config: cfg, Log: log, V1: wired.V1, TradingWS: wired.TradingWS, TradingChat: wired.TradingChat, WA: wired.WA, Hermes: wired.Hermes, Extra: wired.Extra}),
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       30 * time.Second,
		WriteTimeout:      60 * time.Second,
		IdleTimeout:       120 * time.Second,
		MaxHeaderBytes:    32 << 10,
	}

	var egressSrv *http.Server
	if cfg.TradingEgressProxyAddr != "" && wired.TradingEgressProxy != nil {
		egressSrv = wired.NewTradingEgressServer(cfg.TradingEgressProxyAddr)
	}

	errc := make(chan error, 2)
	go func() {
		log.Info("gateway listening", "addr", cfg.HTTPAddr, "env", string(cfg.Env), "version", cfg.Version)
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			errc <- err
		}
	}()
	if egressSrv != nil {
		go func() {
			log.Info("trading egress CONNECT proxy listening", "addr", cfg.TradingEgressProxyAddr)
			if err := egressSrv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
				errc <- err
			}
		}()
	}

	select {
	case err := <-errc:
		return err
	case <-ctx.Done():
	}
	shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if egressSrv != nil {
		_ = egressSrv.Shutdown(shutdownCtx)
	}
	err = srv.Shutdown(shutdownCtx)
	if wired.Auth != nil {
		done := make(chan struct{})
		go func() {
			wired.Auth.WaitSent()
			close(done)
		}()
		select {
		case <-done:
		case <-shutdownCtx.Done():
		}
	}
	return err
}

// healthcheck GETs /healthz on the local listener and returns a process exit code.
func healthcheck() int {
	addr := os.Getenv("NYX_HTTP_ADDR")
	if addr == "" {
		addr = ":8080"
	}
	if strings.HasPrefix(addr, ":") {
		addr = "127.0.0.1" + addr
	}
	c := &http.Client{Timeout: 3 * time.Second}
	resp, err := c.Get("http://" + addr + "/healthz") // #nosec G704 -- loopback address from our own config
	if err != nil {
		return 1
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		return 1
	}
	return 0
}
