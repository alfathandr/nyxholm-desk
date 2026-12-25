// Package config loads and validates gateway configuration.
//
// Configuration is fail-closed (blueprint §10.2 A02): any missing or inconsistent value makes Load
// return an error and the gateway refuses to start. Secrets are read from files (Docker secrets),
// never from plain environment variables.
package config

import (
	"encoding/base64"
	"errors"
	"fmt"
	"log/slog"
	"net/mail"
	"net/url"
	"os"
	"strconv"
	"strings"
)

// Env is the deployment environment.
type Env string

const (
	EnvDev  Env = "dev"
	EnvProd Env = "prod"
)

// R2 holds Cloudflare R2 (S3 API) settings for backups.
type R2 struct {
	AccountID       string
	Bucket          string
	AccessKeyID     string
	SecretAccessKey string
	Endpoint        string // derived: https://<account>.r2.cloudflarestorage.com unless overridden (tests)
}

type HermesProfile struct {
	Name, Slug, BaseURL, APIKey, Model string
}

// Config is the validated gateway configuration.
type Config struct {
	Env       Env
	HTTPAddr  string
	AppOrigin *url.URL
	// ExtraOrigins are additional exact https origins ("https://host[:port]") accepted by the cross-origin
	// check and the trading WebSocket. They never affect redirects, webhooks or WebAuthn; empty = AppOrigin only.
	ExtraOrigins []string
	// APIOrigin is the public origin of the gateway for signed webhooks (api.<domain>); defaults to AppOrigin.
	APIOrigin        *url.URL
	RPID             string
	AllowedEmail     string
	AccessTeamDomain string
	AccessAUD        string
	AccessDisabled   bool // local/e2e only; rejected unless Env=dev and AppOrigin is localhost
	DataDir          string
	LogLevel         slog.Level
	KEK              []byte
	GoogleClientID   string
	GoogleSecret     string
	// Project A (Workspace, Internal) OAuth client for Mail accounts; optional.
	GoogleClientIDA string
	GoogleSecretA   string
	// Microsoft OAuth client for Outlook / Microsoft 365 Mail accounts; optional (can also be configured in-app).
	MicrosoftClientID string
	MicrosoftSecret   string
	MicrosoftTenant   string
	// GmailPubSubTopic (projects/<p>/topics/<t>) and PubSubSAEmail (the push subscription's service account) enable Gmail push; empty = polling only.
	GmailPubSubTopic, PubSubSAEmail string
	R2                              R2
	HermesProfiles                  []HermesProfile
	TradingEngineURL                string   // e.g. http://trading-engine:8090 (on Docker internal backend network)
	TradingEgressProxyAddr          string   // e.g. :8091 (allowlisted HTTP CONNECT proxy on backend network, ADR-0018 Option A)
	TradingProxyToken               string   // optional shared secret for Proxy-Authorization on :8091
	TradingEgressHosts              []string // extra allowlisted hostnames for trading egress CONNECT proxy
	AntigravityOAuthClientID        string   // optional override for Antigravity OAuth client ID in AI Quotas
	AntigravityOAuthClientSecret    string   // optional Google Desktop OAuth client_secret for Antigravity in AI Quotas
	Version                         string
	Build                           string
}

// Source abstracts the environment so Load can be tested.
type Source struct {
	Getenv   func(string) string
	ReadFile func(string) ([]byte, error)
}

// OS returns a Source backed by the real environment and filesystem.
func OS() Source {
	return Source{Getenv: os.Getenv, ReadFile: os.ReadFile}
}

// Load reads configuration from src and validates it.
func Load(src Source) (*Config, error) {
	var errs []error
	fail := func(format string, a ...any) { errs = append(errs, fmt.Errorf(format, a...)) }

	get := func(k, def string) string {
		if v := strings.TrimSpace(src.Getenv(k)); v != "" {
			return v
		}
		return def
	}
	secret := func(envKey string, required bool) string {
		path := strings.TrimSpace(src.Getenv(envKey))
		if path == "" {
			if required {
				fail("%s must point to a secret file", envKey)
			}
			return ""
		}
		b, err := src.ReadFile(path)
		if err != nil {
			fail("%s: cannot read secret file: %v", envKey, err)
			return ""
		}
		return strings.TrimSpace(string(b))
	}

	c := &Config{
		Env:              Env(get("NYX_ENV", "")),
		HTTPAddr:         get("NYX_HTTP_ADDR", ":8080"),
		RPID:             get("NYX_WEBAUTHN_RP_ID", ""),
		AllowedEmail:     strings.ToLower(get("NYX_ALLOWED_EMAIL", "")),
		AccessTeamDomain: get("NYX_ACCESS_TEAM_DOMAIN", ""),
		AccessAUD:        get("NYX_ACCESS_AUD", ""),
		AccessDisabled:   get("NYX_ACCESS_DISABLED", "") == "1",
		DataDir:          get("NYX_DATA_DIR", "/data"),
		Version:          get("NYX_VERSION", "dev"),
		Build:            get("NYX_BUILD", ""),
	}

	if c.Env != EnvDev && c.Env != EnvProd {
		fail("NYX_ENV must be %q or %q", EnvDev, EnvProd)
	}

	switch strings.ToLower(get("NYX_LOG_LEVEL", "info")) {
	case "debug":
		c.LogLevel = slog.LevelDebug
	case "info":
		c.LogLevel = slog.LevelInfo
	case "warn":
		c.LogLevel = slog.LevelWarn
	case "error":
		c.LogLevel = slog.LevelError
	default:
		fail("NYX_LOG_LEVEL must be debug, info, warn or error")
	}

	origin, err := url.Parse(get("NYX_APP_ORIGIN", ""))
	switch {
	case err != nil || origin.Host == "" || origin.Path != "" && origin.Path != "/" || origin.RawQuery != "":
		fail("NYX_APP_ORIGIN must be an origin such as https://app.example.com")
	case origin.Scheme == "https":
		c.AppOrigin = &url.URL{Scheme: "https", Host: origin.Host}
	case origin.Scheme == "http" && c.Env == EnvDev && isLocalhost(origin.Hostname()):
		c.AppOrigin = &url.URL{Scheme: "http", Host: origin.Host}
	default:
		fail("NYX_APP_ORIGIN must use https (http only for localhost in dev)")
	}

	if raw := get("NYX_EXTRA_ORIGINS", ""); raw != "" {
		for _, part := range strings.Split(raw, ",") {
			o := strings.TrimSpace(part)
			if !isExactHTTPSOrigin(o) {
				fail("NYX_EXTRA_ORIGINS: %q must be an exact lowercase https origin such as https://alt.example.com (no pattern, path, trailing slash or default port)", o)
				continue
			}
			c.ExtraOrigins = append(c.ExtraOrigins, o)
		}
	}

	c.APIOrigin = c.AppOrigin
	if raw := get("NYX_API_ORIGIN", ""); raw != "" {
		ao, err := url.Parse(raw)
		switch {
		case err != nil || ao.Host == "" || ao.Path != "" && ao.Path != "/" || ao.RawQuery != "":
			fail("NYX_API_ORIGIN must be an origin such as https://api.example.com")
		case ao.Scheme == "https":
			c.APIOrigin = &url.URL{Scheme: "https", Host: ao.Host}
		case ao.Scheme == "http" && c.Env == EnvDev && isLocalhost(ao.Hostname()):
			c.APIOrigin = &url.URL{Scheme: "http", Host: ao.Host}
		default:
			fail("NYX_API_ORIGIN must use https (http only for localhost in dev)")
		}
	}

	if c.AppOrigin != nil && c.RPID != c.AppOrigin.Hostname() {
		fail("NYX_WEBAUTHN_RP_ID (%q) must equal the host of NYX_APP_ORIGIN (ADR-0006)", c.RPID)
	}

	if a, err := mail.ParseAddress(c.AllowedEmail); err != nil || a.Address != c.AllowedEmail {
		fail("NYX_ALLOWED_EMAIL must be a valid email address")
	}

	if c.AccessDisabled {
		if c.Env != EnvDev || c.AppOrigin == nil || !isLocalhost(c.AppOrigin.Hostname()) {
			fail("NYX_ACCESS_DISABLED=1 is only allowed in dev with a localhost origin")
		}
	} else {
		if c.AccessTeamDomain == "" || strings.ContainsAny(c.AccessTeamDomain, "/: ") {
			fail("NYX_ACCESS_TEAM_DOMAIN must be a bare host such as team.cloudflareaccess.com")
		}
		if c.AccessAUD == "" {
			fail("NYX_ACCESS_AUD is required")
		}
	}

	if !strings.HasPrefix(c.DataDir, "/") && c.Env == EnvProd {
		fail("NYX_DATA_DIR must be absolute in prod")
	}

	kekB64 := secret("NYX_KEK_FILE", true)
	if kekB64 != "" {
		kek, err := base64.StdEncoding.DecodeString(kekB64)
		if err != nil || len(kek) != 32 {
			fail("KEK must be 32 random bytes, base64 encoded")
		} else {
			c.KEK = kek
		}
	}

	c.GoogleClientID = get("NYX_GOOGLE_CLIENT_ID", "")
	c.GoogleSecret = secret("NYX_GOOGLE_CLIENT_SECRET_FILE", false)
	c.GoogleClientIDA = get("NYX_GOOGLE_CLIENT_ID_A", "")
	c.GmailPubSubTopic = get("NYX_GMAIL_PUBSUB_TOPIC", "")
	c.PubSubSAEmail = get("NYX_PUBSUB_SA_EMAIL", "")
	c.GoogleSecretA = secret("NYX_GOOGLE_CLIENT_SECRET_A_FILE", false)
	c.MicrosoftClientID = get("NYX_MICROSOFT_CLIENT_ID", "")
	c.MicrosoftSecret = secret("NYX_MICROSOFT_CLIENT_SECRET_FILE", false)
	c.MicrosoftTenant = get("NYX_MICROSOFT_TENANT", "common")
	c.AntigravityOAuthClientID = get("NYX_ANTIGRAVITY_OAUTH_CLIENT_ID", "")
	c.AntigravityOAuthClientSecret = secret("NYX_ANTIGRAVITY_OAUTH_CLIENT_SECRET_FILE", false)
	if c.AntigravityOAuthClientSecret == "" {
		c.AntigravityOAuthClientSecret = get("NYX_ANTIGRAVITY_OAUTH_CLIENT_SECRET", "")
	}

	for _, profile := range []struct{ prefix, name, slug, model string }{
		{"HERMES_DEFAULT_", "Default", "default", "hermes-agent"},
		{"HERMES_SOCIAL_", "Social Agency", "social-agency", "social-agency"},
	} {
		baseURL := get(profile.prefix+"BASE_URL", "")
		key := get(profile.prefix+"API_KEY", "")
		keyFile := get(profile.prefix+"API_KEY_FILE", "")
		model := get(profile.prefix+"MODEL", "")
		if baseURL == "" && key == "" && keyFile == "" && model == "" {
			continue
		}
		if keyFile != "" {
			if key != "" {
				fail("%sAPI_KEY and %sAPI_KEY_FILE are mutually exclusive", profile.prefix, profile.prefix)
				continue
			}
			key = secret(profile.prefix+"API_KEY_FILE", true)
		}
		if baseURL == "" || key == "" {
			fail("%sBASE_URL and %sAPI_KEY (or API_KEY_FILE) are required together", profile.prefix, profile.prefix)
			continue
		}
		if model == "" {
			model = profile.model
		}
		c.HermesProfiles = append(c.HermesProfiles, HermesProfile{
			Name: profile.name, Slug: profile.slug, BaseURL: baseURL, APIKey: key, Model: model,
		})
	}
	if len(c.HermesProfiles) == 2 && c.HermesProfiles[0].APIKey == c.HermesProfiles[1].APIKey {
		fail("Hermes profiles must use separate API keys")
	}

	c.R2 = R2{
		AccountID:       get("NYX_R2_ACCOUNT_ID", ""),
		Bucket:          get("NYX_R2_BUCKET", ""),
		AccessKeyID:     secret("NYX_R2_ACCESS_KEY_ID_FILE", false),
		SecretAccessKey: secret("NYX_R2_SECRET_ACCESS_KEY_FILE", false),
		Endpoint:        get("NYX_R2_ENDPOINT", ""),
	}
	if c.R2.Endpoint == "" && c.R2.AccountID != "" {
		c.R2.Endpoint = "https://" + c.R2.AccountID + ".r2.cloudflarestorage.com"
	}
	if c.R2.Bucket != "" && (c.R2.AccessKeyID == "" || c.R2.SecretAccessKey == "" || c.R2.Endpoint == "") {
		fail("R2 bucket set but account id / access key / secret are incomplete")
	}

	c.TradingEngineURL = get("NYX_TRADING_ENGINE_URL", "")
	c.TradingEgressProxyAddr = get("NYX_TRADING_EGRESS_PROXY_ADDR", "")
	c.TradingProxyToken = get("NYX_TRADING_PROXY_TOKEN", "")
	if rawHosts := get("NYX_TRADING_EGRESS_HOSTS", ""); rawHosts != "" {
		for _, part := range strings.Split(rawHosts, ",") {
			if h := strings.TrimSpace(part); h != "" {
				c.TradingEgressHosts = append(c.TradingEgressHosts, h)
			}
		}
	}

	if len(errs) > 0 {
		return nil, errors.Join(errs...)
	}
	return c, nil
}

// R2Configured reports whether R2 backups can be used.
func (c *Config) R2Configured() bool { return c.R2.Bucket != "" }

// GoogleAConfigured reports whether the Workspace (project A) client is configured.
func (c *Config) GoogleAConfigured() bool { return c.GoogleClientIDA != "" && c.GoogleSecretA != "" }

// GoogleConfigured reports whether Google OAuth can be used.
func (c *Config) GoogleConfigured() bool { return c.GoogleClientID != "" && c.GoogleSecret != "" }

// isExactHTTPSOrigin reports whether s is spelled exactly as a browser sends it in the Origin header:
// https, a lowercase ASCII host and an optional non-default port. The character set also excludes every
// glob metacharacter, because the WebSocket library treats allowed origins as path.Match patterns.
func isExactHTTPSOrigin(s string) bool {
	hostport, ok := strings.CutPrefix(s, "https://")
	if !ok {
		return false
	}
	host, port, hasPort := strings.Cut(hostport, ":")
	if hasPort {
		n, err := strconv.ParseUint(port, 10, 16)
		if err != nil || n == 0 || n == 443 || strconv.FormatUint(n, 10) != port {
			return false
		}
	}
	for _, label := range strings.Split(host, ".") {
		if label == "" || strings.Trim(label, "abcdefghijklmnopqrstuvwxyz0123456789-") != "" {
			return false
		}
	}
	return true
}

func isLocalhost(h string) bool { return h == "localhost" || h == "127.0.0.1" || h == "::1" }
