package config

import (
	"encoding/base64"
	"errors"
	"slices"
	"strings"
	"testing"
)

func validEnv() (map[string]string, map[string]string) {
	kek := base64.StdEncoding.EncodeToString(make([]byte, 32))
	env := map[string]string{
		"NYX_ENV":               "prod",
		"NYX_APP_ORIGIN":        "https://app.alfathandr.tech",
		"NYX_DATABASE_URL_FILE": "/run/secrets/gateway_database_url",
		"NYX_KEK_FILE":          "/run/secrets/kek",
	}
	files := map[string]string{"/run/secrets/kek": kek + "\n", "/run/secrets/gateway_database_url": "postgresql://app@db/nyxholm\n"}
	return env, files
}

func withEngines(env, files map[string]string) {
	env["NYX_ENGINES_HOST"] = "trading-engine"
	env["NYX_ENGINES_DATABASE_URL_FILE"] = "/run/secrets/engines_database_url"
	env["NYX_ENGINES_TOKEN_FILE"] = "/run/secrets/engines_token"
	env["NYX_TRADING_EGRESS_PROXY_ADDR"] = ":8091"
	files["/run/secrets/engines_database_url"] = "postgresql://penyedia@db/nyxholm"
	files["/run/secrets/engines_token"] = strings.Repeat("t", 40)
}

func load(env, files map[string]string) (*Config, error) {
	return Load(Source{
		Getenv: func(k string) string { return env[k] },
		ReadFile: func(p string) ([]byte, error) {
			if v, ok := files[p]; ok {
				return []byte(v), nil
			}
			return nil, errors.New("not found")
		},
	})
}

func TestLoadValid(t *testing.T) {
	env, files := validEnv()
	c, err := load(env, files)
	if err != nil {
		t.Fatal(err)
	}
	if c.AppOrigin.String() != "https://app.alfathandr.tech" || len(c.KEK) != 32 || c.HTTPAddr != ":8080" || c.DatabaseURL != "postgresql://app@db/nyxholm" {
		t.Fatalf("unexpected config: %+v", c)
	}
}

func TestLoadEngines(t *testing.T) {
	env, files := validEnv()
	withEngines(env, files)
	c, err := load(env, files)
	if err != nil || c.EnginesHost != "trading-engine" || c.EnginesDatabaseURL == "" || len(c.EnginesToken) != 40 {
		t.Fatalf("%+v %v", c, err)
	}
}

func TestLoadFailsClosed(t *testing.T) {
	cases := map[string]func(env, files map[string]string){
		"missing env":         func(e, _ map[string]string) { delete(e, "NYX_ENV") },
		"bad env":             func(e, _ map[string]string) { e["NYX_ENV"] = "staging" },
		"http origin in prod": func(e, _ map[string]string) { e["NYX_APP_ORIGIN"] = "http://app.alfathandr.tech" },
		"origin with path":    func(e, _ map[string]string) { e["NYX_APP_ORIGIN"] = "https://app.alfathandr.tech/x" },
		"missing kek":         func(e, _ map[string]string) { delete(e, "NYX_KEK_FILE") },
		"unreadable kek":      func(e, f map[string]string) { delete(f, "/run/secrets/kek") },
		"short kek": func(_, f map[string]string) {
			f["/run/secrets/kek"] = base64.StdEncoding.EncodeToString(make([]byte, 16))
		},
		"non-base64 kek":           func(_, f map[string]string) { f["/run/secrets/kek"] = "!!!" },
		"bad log level":            func(e, _ map[string]string) { e["NYX_LOG_LEVEL"] = "chatty" },
		"short engine token":       func(e, f map[string]string) { withEngines(e, f); f["/run/secrets/engines_token"] = "short" },
		"engines without database": func(e, f map[string]string) { withEngines(e, f); delete(e, "NYX_ENGINES_DATABASE_URL_FILE") },
		"engines without proxy":    func(e, f map[string]string) { withEngines(e, f); delete(e, "NYX_TRADING_EGRESS_PROXY_ADDR") },
		"missing database url":     func(e, _ map[string]string) { delete(e, "NYX_DATABASE_URL_FILE") },
	}
	for name, mutate := range cases {
		t.Run(name, func(t *testing.T) {
			env, files := validEnv()
			mutate(env, files)
			if c, err := load(env, files); err == nil {
				t.Fatalf("expected error, got config %+v", c)
			}
		})
	}
}

func TestExtraOrigins(t *testing.T) {
	valid := map[string][]string{
		"":                        nil,
		"  ":                      nil,
		"https://alt.example.com": {"https://alt.example.com"},
		" https://alt.example.com , https://b.example.com:8443 ": {"https://alt.example.com", "https://b.example.com:8443"},
	}
	for raw, want := range valid {
		env, files := validEnv()
		env["NYX_EXTRA_ORIGINS"] = raw
		c, err := load(env, files)
		if err != nil {
			t.Fatalf("%q: %v", raw, err)
		}
		if !slices.Equal(c.ExtraOrigins, want) {
			t.Fatalf("%q: got %q want %q", raw, c.ExtraOrigins, want)
		}
		if c.AppOrigin.String() != "https://app.alfathandr.tech" || c.APIOrigin != c.AppOrigin {
			t.Fatalf("%q must not affect other origins: %+v", raw, c)
		}
	}

	for _, raw := range []string{
		"*", "https://*", "https://*.example.com", "https://a?t.example.com", "https://[ab].example.com", `https://a\b.example.com`,
		"http://alt.example.com", "http://localhost:3100", "alt.example.com", "//alt.example.com", "null", "https://",
		"https://alt.example.com/", "https://alt.example.com/x", "https://alt.example.com?q=1", "https://alt.example.com#f",
		"https://user@alt.example.com", "https://Alt.example.com", "HTTPS://alt.example.com", "https://ält.example.com",
		"https://alt..example.com", "https://.example.com", "https://alt.example.com.",
		"https://alt.example.com:", "https://alt.example.com:443", "https://alt.example.com:0", "https://alt.example.com:08443",
		"https://alt.example.com:65536", "https://alt.example.com:x",
		"https://a.example.com https://b.example.com", "https://a.example.com,", "https://a.example.com,,https://b.example.com",
		"https://a.example.com,https://*.example.com",
	} {
		t.Run(raw, func(t *testing.T) {
			env, files := validEnv()
			env["NYX_EXTRA_ORIGINS"] = raw
			if c, err := load(env, files); err == nil || !strings.Contains(err.Error(), "NYX_EXTRA_ORIGINS") {
				t.Fatalf("must be rejected, got config %+v err %v", c, err)
			}
		})
	}
}

func TestLoadReportsAllProblemsAtOnce(t *testing.T) {
	_, err := load(map[string]string{}, map[string]string{})
	if err == nil {
		t.Fatal("expected error")
	}
	for _, want := range []string{"NYX_ENV", "NYX_APP_ORIGIN", "NYX_KEK_FILE"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("error should mention %s: %v", want, err)
		}
	}
}

func TestDevMayUseHTTPOnLocalhostOnly(t *testing.T) {
	env, files := validEnv()
	env["NYX_ENV"] = "dev"
	env["NYX_APP_ORIGIN"] = "http://localhost:3100"
	if c, err := load(env, files); err != nil || c.AppOrigin.Scheme != "http" {
		t.Fatalf("localhost: %+v %v", c, err)
	}
	env["NYX_APP_ORIGIN"] = "http://app-dev.alfathandr.tech"
	if _, err := load(env, files); err == nil {
		t.Fatal("http must be rejected for a public host")
	}
}

func TestHermesGatewayProfilesReadSeparateServerSecrets(t *testing.T) {
	env, files := validEnv()
	env["HERMES_DEFAULT_BASE_URL"] = "https://api.example.com/v1"
	env["HERMES_DEFAULT_API_KEY_FILE"] = "/run/secrets/hermes-default"
	files["/run/secrets/hermes-default"] = "default-test-secret\n"
	env["HERMES_SOCIAL_BASE_URL"] = "https://api.example.com/p/social-agency/v1"
	env["HERMES_SOCIAL_API_KEY"] = "social-test-secret"

	cfg, err := load(env, files)
	if err != nil {
		t.Fatal(err)
	}
	if len(cfg.HermesProfiles) != 2 || cfg.HermesProfiles[0].Model != "hermes-agent" ||
		cfg.HermesProfiles[1].Model != "social-agency" || cfg.HermesProfiles[0].APIKey == cfg.HermesProfiles[1].APIKey {
		t.Fatal("wrong aliases or credentials for Hermes profiles")
	}
	env["HERMES_SOCIAL_API_KEY"] = "default-test-secret"
	if _, err := load(env, files); err == nil || strings.Contains(err.Error(), "default-test-secret") {
		t.Fatal("matching keys should fail validation without exposing the value")
	}
}
