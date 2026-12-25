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
		"NYX_ENV":                "prod",
		"NYX_APP_ORIGIN":         "https://app.alfathandr.tech",
		"NYX_WEBAUTHN_RP_ID":     "app.alfathandr.tech",
		"NYX_ALLOWED_EMAIL":      "alfathandr@gmail.com",
		"NYX_ACCESS_TEAM_DOMAIN": "alfath.cloudflareaccess.com",
		"NYX_ACCESS_AUD":         "aud123",
		"NYX_DATA_DIR":           "/data",
		"NYX_KEK_FILE":           "/run/secrets/kek",
	}
	files := map[string]string{"/run/secrets/kek": kek + "\n"}
	return env, files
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
	if c.AppOrigin.String() != "https://app.alfathandr.tech" || len(c.KEK) != 32 || c.HTTPAddr != ":8080" {
		t.Fatalf("unexpected config: %+v", c)
	}
	if c.R2Configured() || c.GoogleConfigured() {
		t.Fatal("optional integrations must default to off")
	}
}

func TestLoadFailsClosed(t *testing.T) {
	cases := map[string]func(env, files map[string]string){
		"missing env":           func(e, _ map[string]string) { delete(e, "NYX_ENV") },
		"bad env":               func(e, _ map[string]string) { e["NYX_ENV"] = "staging" },
		"http origin in prod":   func(e, _ map[string]string) { e["NYX_APP_ORIGIN"] = "http://app.alfathandr.tech" },
		"origin with path":      func(e, _ map[string]string) { e["NYX_APP_ORIGIN"] = "https://app.alfathandr.tech/x" },
		"rp id mismatch":        func(e, _ map[string]string) { e["NYX_WEBAUTHN_RP_ID"] = "alfathandr.tech" },
		"bad email":             func(e, _ map[string]string) { e["NYX_ALLOWED_EMAIL"] = "not-an-email" },
		"missing aud":           func(e, _ map[string]string) { delete(e, "NYX_ACCESS_AUD") },
		"team domain with path": func(e, _ map[string]string) { e["NYX_ACCESS_TEAM_DOMAIN"] = "https://x.cloudflareaccess.com/" },
		"missing kek":           func(e, _ map[string]string) { delete(e, "NYX_KEK_FILE") },
		"unreadable kek":        func(e, f map[string]string) { delete(f, "/run/secrets/kek") },
		"short kek": func(_, f map[string]string) {
			f["/run/secrets/kek"] = base64.StdEncoding.EncodeToString(make([]byte, 16))
		},
		"non-base64 kek":          func(_, f map[string]string) { f["/run/secrets/kek"] = "!!!" },
		"bad log level":           func(e, _ map[string]string) { e["NYX_LOG_LEVEL"] = "chatty" },
		"relative data dir":       func(e, _ map[string]string) { e["NYX_DATA_DIR"] = "data" },
		"access disabled in prod": func(e, _ map[string]string) { e["NYX_ACCESS_DISABLED"] = "1" },
		"r2 incomplete":           func(e, _ map[string]string) { e["NYX_R2_BUCKET"] = "b"; e["NYX_R2_ACCOUNT_ID"] = "acc" },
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
		if c.AppOrigin.String() != "https://app.alfathandr.tech" || c.RPID != "app.alfathandr.tech" || c.APIOrigin != c.AppOrigin {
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
	for _, want := range []string{"NYX_ENV", "NYX_APP_ORIGIN", "NYX_ALLOWED_EMAIL", "NYX_KEK_FILE"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("error should mention %s: %v", want, err)
		}
	}
}

func TestDevLocalhostAndAccessDisabled(t *testing.T) {
	env, files := validEnv()
	env["NYX_ENV"] = "dev"
	env["NYX_APP_ORIGIN"] = "http://localhost:3100"
	env["NYX_WEBAUTHN_RP_ID"] = "localhost"
	env["NYX_ACCESS_DISABLED"] = "1"
	delete(env, "NYX_ACCESS_AUD")
	delete(env, "NYX_ACCESS_TEAM_DOMAIN")
	c, err := load(env, files)
	if err != nil {
		t.Fatal(err)
	}
	if !c.AccessDisabled || c.AppOrigin.Scheme != "http" {
		t.Fatalf("unexpected: %+v", c)
	}
	env["NYX_APP_ORIGIN"] = "https://app-dev.alfathandr.tech"
	env["NYX_WEBAUTHN_RP_ID"] = "app-dev.alfathandr.tech"
	if _, err := load(env, files); err == nil {
		t.Fatal("access bypass must be rejected for a non-localhost origin")
	}
}

func TestR2EndpointDerivedAndSecretsRead(t *testing.T) {
	env, files := validEnv()
	env["NYX_R2_BUCKET"] = "nyxholm-dev-backup"
	env["NYX_R2_ACCOUNT_ID"] = "abc123"
	env["NYX_R2_ACCESS_KEY_ID_FILE"] = "/run/secrets/r2id"
	env["NYX_R2_SECRET_ACCESS_KEY_FILE"] = "/run/secrets/r2sec"
	env["NYX_GOOGLE_CLIENT_ID"] = "cid"
	env["NYX_GOOGLE_CLIENT_SECRET_FILE"] = "/run/secrets/gsec"
	files["/run/secrets/r2id"], files["/run/secrets/r2sec"], files["/run/secrets/gsec"] = "id\n", "sec\n", "gs\n"
	c, err := load(env, files)
	if err != nil {
		t.Fatal(err)
	}
	if !c.R2Configured() || c.R2.Endpoint != "https://abc123.r2.cloudflarestorage.com" || c.R2.SecretAccessKey != "sec" {
		t.Fatalf("r2: %+v", c.R2)
	}
	if !c.GoogleConfigured() || c.GoogleSecret != "gs" {
		t.Fatal("google not configured")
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
