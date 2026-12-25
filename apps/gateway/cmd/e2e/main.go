//go:build e2e

// Command e2e runs the gateway against in-process fakes (Google, R2) for browser end-to-end tests and local
// UI development. It is excluded from normal builds by the `e2e` build tag and refuses to start unless
// NYX_E2E=1 and it is bound to localhost. It exposes /__e2e/* control routes to reset state and flip the fakes.
package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"log"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"golang.org/x/oauth2"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/aiquota"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/cfx/cffake"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/config"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/ghx/ghfake"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/googlefake"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpapi"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/objstore"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/r2x/r2fake"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/server"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx/sshtest"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/wax/wafake"
)

type instance struct {
	handler http.Handler
	fake    *googlefake.Server
	r2      *objstore.Memory
	wired   *server.Wired
	cancel  context.CancelFunc
	st      *store.Store
}

func main() {
	if os.Getenv("NYX_E2E") != "1" {
		log.Fatal("e2e server requires NYX_E2E=1")
	}
	addr := os.Getenv("NYX_HTTP_ADDR")
	if addr == "" {
		addr = "127.0.0.1:8080"
	}
	if host, _, err := net.SplitHostPort(addr); err != nil || (host != "127.0.0.1" && host != "localhost") {
		log.Fatal("e2e server must listen on localhost")
	}
	origin := os.Getenv("NYX_APP_ORIGIN")
	if origin == "" {
		origin = "http://localhost:3100"
	}
	u, err := url.Parse(origin)
	if err != nil {
		log.Fatal(err)
	}

	midtrans := newFakeMidtrans("e2e-midtrans-key")
	defer midtrans.srv.Close()

	cf := cffake.New("e2e-cf-token-0123456789abcdef")
	wa := wafake.New()
	gh := ghfake.New()
	r2s := r2fake.New()
	defer cf.Close()
	ai := newFakeAI()
	defer ai.srv.Close()
	aiq := newFakeAIQuota()
	defer aiq.srv.Close()

	var cur atomic.Pointer[instance]
	build := func(keepFake *googlefake.Server, keepR2 *objstore.Memory) *instance {
		dir, err := os.MkdirTemp("", "nyxholm-e2e-")
		if err != nil {
			log.Fatal(err)
		}
		ctx, cancel := context.WithCancel(context.Background())
		st, err := store.Open(ctx, filepath.Join(dir, "gateway.db"))
		if err != nil {
			log.Fatal(err)
		}
		kek := make([]byte, 32)
		_, _ = rand.Read(kek)
		cfg := &config.Config{
			Env: config.EnvDev, AppOrigin: &url.URL{Scheme: u.Scheme, Host: u.Host}, APIOrigin: &url.URL{Scheme: "http", Host: addr}, RPID: u.Hostname(), AllowedEmail: "alfathandr@gmail.com",
			AccessDisabled: true, KEK: kek, GoogleClientID: "e2e-client", GoogleSecret: "e2e-secret", GoogleClientIDA: "e2e-client-a", GoogleSecretA: "e2e-secret-a", Version: "e2e", DataDir: dir,
		}
		fake, r2 := keepFake, keepR2
		if fake == nil {
			fake, r2 = googlefake.NewServer(), objstore.NewMemory()
		}
		fake.PerAccount = true
		log := slog.New(slog.NewTextHandler(os.Stderr, &slog.HandlerOptions{Level: slog.LevelWarn}))
		w, err := server.Build(ctx, cfg, st, log, server.Options{
			HTTPClient:        egress.NewPolicy().AllowPrivateForTests().Client(10 * time.Second),
			DriveEndpoint:     fake.URL,
			GoogleEndpoint:    &oauth2.Endpoint{AuthURL: fake.AuthEndpoint(), TokenURL: fake.TokenEndpoint()},
			RevokeURL:         fake.RevokeEndpoint(),
			Verifier:          googlefake.Verifier{Verified: true},
			R2:                r2,
			HIBPBase:          fake.URL + "/hibp",
			SSHPolicy:         sshx.DialPolicy{AllowLoopback: true},
			MonitorEvery:      time.Second,
			PublicHTTP:        egress.NewPolicy("*").AllowPrivateForTests().Client(10 * time.Second),
			MidtransBase:      midtrans.srv.URL,
			CloudflareBase:    cf.URL,
			GitHubBase:        gh.URL,
			R2ObjectsEndpoint: r2s.URL,
			GoogleAPIBase:     fake.URL,
			AIQuotaEndpoints:  aiq.endpoints(),
		})
		if err != nil {
			log.Error("build failed", "err", err)
			os.Exit(1)
		}
		go w.Run(ctx)
		return &instance{handler: httpapi.NewRouter(httpapi.Deps{Config: cfg, Log: log, V1: w.V1, WS: w.WS, Fwd: w.Fwd, Hooks: w.Hooks, AI: w.AI, CF: w.CF, GAPI: w.GAPI, Mail: w.Mail, WA: w.WA, Hermes: w.Hermes, Events: w.Events, GH: w.GH, SSHStream: w.SSHStream, MonFollow: w.MonFollow, Extra: w.Extra}), fake: fake, r2: r2, wired: w, cancel: cancel, st: st}
	}
	cur.Store(build(nil, nil))

	mux := http.NewServeMux()
	// reset: brand-new world. reset?keep=google: a NEW gateway (empty database, different KEK) in front of the
	// SAME Google account and R2 bucket — what a replacement VPS looks like after a total server loss.
	mux.HandleFunc("POST /__e2e/reset", func(w http.ResponseWriter, r *http.Request) {
		old := cur.Load()
		var next *instance
		if r.URL.Query().Get("keep") == "google" {
			next = build(old.fake, old.r2)
		} else {
			next = build(nil, nil)
		}
		cur.Store(next)
		cf.Reset()
		wa.Reset()
		gh.Reset()
		r2s.Reset()
		old.wired.SSH.CloseAll() // end terminals before their database goes away
		old.cancel()
		if r.URL.Query().Get("keep") != "google" {
			old.fake.Close()
		}
		_ = old.st.Close()
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("POST /__e2e/drive/wipe", func(w http.ResponseWriter, _ *http.Request) {
		cur.Load().fake.WipeVault()
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("POST /__e2e/google/revoke", func(w http.ResponseWriter, r *http.Request) {
		cur.Load().fake.RevokeGrant = r.URL.Query().Get("on") != "0"
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("GET /__e2e/state", func(w http.ResponseWriter, _ *http.Request) {
		i := cur.Load()
		backups, _ := i.r2.List(r2ctx, "vault/")
		var buf bytes.Buffer
		_ = json.NewEncoder(&buf).Encode(map[string]any{"vaultInDrive": i.fake.Exists(), "backups": len(backups), "driveBytes": len(i.fake.FileData)})
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write(buf.Bytes())
	})
	mux.HandleFunc("POST /__e2e/backup", func(w http.ResponseWriter, r *http.Request) {
		if _, _, err := cur.Load().wired.Features.Vault.Backup(r.Context(), true); err != nil {
			http.Error(w, err.Error(), http.StatusInternalServerError)
			return
		}
		w.WriteHeader(http.StatusNoContent)
	})
	// Two in-process SSH servers: a target and a jump host (password "pw", user "alice").
	sshA, sshB := sshtest.Start("pw"), sshtest.Start("pw")
	homeA, _ := os.MkdirTemp("", "nyxholm-e2e-ssh-a-")
	homeB, _ := os.MkdirTemp("", "nyxholm-e2e-ssh-b-")
	sshA.Home, sshB.Home = homeA, homeB
	defer sshA.Close()
	defer sshB.Close()
	mux.HandleFunc("GET /__e2e/ssh", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"a": map[string]any{"host": sshA.Host, "port": sshA.Port, "fingerprint": sshA.Fingerprint(), "home": homeA},
			"b": map[string]any{"host": sshB.Host, "port": sshB.Port, "fingerprint": sshB.Fingerprint(), "home": homeB},
		})
	})
	// Lets a test change a file behind the app's back (editor conflict detection).
	mux.HandleFunc("POST /__e2e/ssh/write", func(w http.ResponseWriter, r *http.Request) {
		var in struct{ Server, Path, Content string }
		if json.NewDecoder(r.Body).Decode(&in) != nil || strings.Contains(in.Path, "..") {
			http.Error(w, "bad", http.StatusBadRequest)
			return
		}
		home := homeA
		if in.Server == "b" {
			home = homeB
		}
		p := filepath.Join(home, filepath.Clean("/"+in.Path))
		_ = os.MkdirAll(filepath.Dir(p), 0o755)
		if err := os.WriteFile(p, []byte(in.Content), 0o644); err != nil {
			http.Error(w, err.Error(), 500)
			return
		}
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("POST /__e2e/ssh/rotate", func(w http.ResponseWriter, _ *http.Request) {
		sshA.RotateHostKey()
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("POST /__e2e/midtrans/set", func(w http.ResponseWriter, r *http.Request) {
		var in struct{ Order, Status, Type, Amount, Time string }
		if json.NewDecoder(r.Body).Decode(&in) != nil || in.Order == "" {
			http.Error(w, "bad", http.StatusBadRequest)
			return
		}
		midtrans.set(in.Order, in.Status, in.Type, in.Amount, in.Time)
		w.WriteHeader(http.StatusNoContent)
	})
	// Two OpenAI-compatible fakes: "bad" always answers 429, "good" streams a short answer. Keys: e2e-ai-key.
	mux.HandleFunc("GET /__e2e/ai", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]string{"good": ai.srv.URL + "/good/v1", "bad": ai.srv.URL + "/bad/v1", "key": "e2e-ai-key"})
	})
	mux.HandleFunc("GET /__e2e/cloudflare", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]string{"token": "e2e-cf-token-0123456789abcdef", "zone": cf.ZoneID("example.com")})
	})
	// Which Google account the next consent screen "signs in" as (multi-account Mail), and new mail arriving in an inbox.
	mux.HandleFunc("POST /__e2e/google/account", func(w http.ResponseWriter, r *http.Request) {
		cur.Load().fake.IDEmail = r.URL.Query().Get("email")
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("POST /__e2e/mail/deliver", func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		cur.Load().fake.Deliver(q.Get("to"), q.Get("from"), q.Get("subject"), q.Get("body"))
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("GET /__e2e/wa", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]string{"url": wa.URL, "key": wafake.Key})
	})
	mux.HandleFunc("POST /__e2e/wa/incoming", func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		wa.Incoming(q.Get("session"), q.Get("chat"), q.Get("name"), q.Get("body"))
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("POST /__e2e/wa/event", func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		wa.Event(q.Get("session"), q.Get("event"), map[string]any{"callId": "call-1", "from": q.Get("from"), "name": q.Get("name")})
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("POST /__e2e/wa/reset", func(w http.ResponseWriter, _ *http.Request) { wa.Reset(); w.WriteHeader(http.StatusNoContent) })
	mux.HandleFunc("GET /__e2e/github", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]string{"token": ghfake.Token})
	})
	mux.HandleFunc("POST /__e2e/github/fail", func(w http.ResponseWriter, r *http.Request) {
		gh.FailMain(r.URL.Query().Get("repo"))
		cur.Load().wired.GHSvc.Poll(r.Context(), cur.Load().wired.Notif)
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("GET /__e2e/github/calls", func(w http.ResponseWriter, _ *http.Request) {
		c, d, rr := gh.Snapshot()
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"calls": c, "dispatched": d, "reruns": rr})
	})
	mux.HandleFunc("GET /__e2e/r2", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"keys": r2s.Keys("assets")})
	})
	mux.HandleFunc("POST /__e2e/cloudflare/watch", func(w http.ResponseWriter, r *http.Request) {
		in := cur.Load().wired
		in.CFSvc.Watch(r.Context(), in.Notif)
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("POST /__e2e/cloudflare/tunnel", func(w http.ResponseWriter, r *http.Request) {
		cf.SetTunnelStatus(r.URL.Query().Get("status"))
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) { cur.Load().handler.ServeHTTP(w, r) })

	log.Printf("e2e gateway on %s (origin %s)", addr, origin)
	srv := &http.Server{Addr: addr, Handler: mux, ReadHeaderTimeout: 5 * time.Second}
	log.Fatal(srv.ListenAndServe())
}

var r2ctx = context.Background()

// fakeMidtrans answers GET /v2/{order}/status like Midtrans' Core API (Basic auth with the key as username).
type fakeMidtrans struct {
	srv    *httptest.Server
	mu     sync.Mutex
	orders map[string]string
}

func newFakeMidtrans(key string) *fakeMidtrans {
	f := &fakeMidtrans{orders: map[string]string{}}
	f.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		user, _, _ := r.BasicAuth()
		if r.Method != http.MethodGet || user != key {
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte(`{"status_code":"401","status_message":"Unauthorized"}`))
			return
		}
		id := strings.TrimSuffix(strings.TrimPrefix(r.URL.Path, "/v2/"), "/status")
		if b, ok := f.orders[id]; ok {
			_, _ = w.Write([]byte(b))
			return
		}
		_, _ = w.Write([]byte(`{"status_code":"404","status_message":"Transaction doesn't exist."}`))
	}))
	return f
}

func (f *fakeMidtrans) set(order, status, ptype, amount, when string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	b, _ := json.Marshal(map[string]string{"status_code": "200", "transaction_id": "tx-" + order, "order_id": order, "gross_amount": amount, "payment_type": ptype, "transaction_time": when, "transaction_status": status, "fraud_status": "accept"})
	f.orders[order] = string(b)
}

type fakeAI struct{ srv *httptest.Server }

func newFakeAI() *fakeAI {
	f := &fakeAI{}
	f.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer e2e-ai-key" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		if strings.HasPrefix(r.URL.Path, "/bad/") {
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = w.Write([]byte("rate limited"))
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fl, _ := w.(http.Flusher)
		for _, part := range []string{"Hello ", "from ", "the fake model"} {
			b, _ := json.Marshal(map[string]any{"choices": []map[string]any{{"delta": map[string]string{"content": part}}}})
			_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
			if fl != nil {
				fl.Flush()
			}
		}
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	return f
}

type fakeAIQuota struct{ srv *httptest.Server }

func (f *fakeAIQuota) endpoints() *aiquota.Endpoints {
	return &aiquota.Endpoints{
		ClaudeUsageURL:      f.srv.URL + "/claude/usage",
		ClaudeTokenURL:      f.srv.URL + "/claude/token",
		ClaudeAuthorizeURL:  "https://claude.ai/oauth/authorize",
		CodexUsageURL:       f.srv.URL + "/codex/usage",
		CodexTokenURL:       f.srv.URL + "/codex/token",
		CodexAuthorizeURL:   "https://auth.openai.com/oauth/authorize",
		AntigravityDailyURL: f.srv.URL + "/antigravity/daily",
		AntigravityProdURL:  f.srv.URL + "/antigravity/prod",
		GoogleTokenURL:      f.srv.URL + "/google/token",
		GoogleAuthorizeURL:  "https://accounts.google.com/o/oauth2/v2/auth",
		OpenCodeUsageURL:    f.srv.URL + "/opencode/usage",
	}
}

func newFakeAIQuota() *fakeAIQuota {
	f := &fakeAIQuota{}
	f.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		now := time.Now().UTC()
		tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/claude/usage":
			switch tok {
			case "claude-free":
				w.WriteHeader(http.StatusForbidden)
			case "claude-backup":
				_ = json.NewEncoder(w).Encode(map[string]any{
					"subscription_type": "pro",
					"five_hour":         map[string]any{"utilization": 14, "resets_at": now.Add(4*time.Hour + 10*time.Minute).Format(time.RFC3339)},
					"seven_day":         map[string]any{"utilization": 22, "resets_at": now.Add(5 * 24 * time.Hour).Format(time.RFC3339)},
				})
			default:
				_ = json.NewEncoder(w).Encode(map[string]any{
					"subscription_type": "max",
					"five_hour":         map[string]any{"utilization": 68, "resets_at": now.Add(48 * time.Minute).Format(time.RFC3339)},
					"seven_day":         map[string]any{"utilization": 44, "resets_at": now.Add(3*24*time.Hour + 6*time.Hour).Format(time.RFC3339)},
					"seven_day_opus":    map[string]any{"utilization": 31, "resets_at": now.Add(3*24*time.Hour + 6*time.Hour).Format(time.RFC3339)},
					"extra_usage":       map[string]any{"is_enabled": true, "used_credits": 850, "monthly_limit": 5000},
				})
			}
		case "/codex/usage":
			if tok == "codex-free" {
				_ = json.NewEncoder(w).Encode(map[string]any{"plan_type": "free"})
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"plan_type": "pro",
				"rate_limit": map[string]any{
					"allowed":       true,
					"limit_reached": false,
					"primary_window": map[string]any{
						"used_percent":         26,
						"limit_window_seconds": 18000,
						"reset_at":             now.Add(2*time.Hour + 15*time.Minute).Unix(),
					},
					"secondary_window": map[string]any{
						"used_percent":         51,
						"limit_window_seconds": 604800,
						"reset_at":             now.Add(4*24*time.Hour + 3*time.Hour).Unix(),
					},
				},
			})
		case "/antigravity/daily", "/antigravity/prod":
			if tok == "ag-free" {
				w.WriteHeader(http.StatusForbidden)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"response": map[string]any{
					"paidTier": map[string]any{"name": "Google AI Ultra"},
					"groups": []any{
						map[string]any{
							"displayName": "Gemini Models",
							"buckets": []any{
								map[string]any{"bucketId": "gemini-5h", "displayName": "5-hour", "remainingFraction": 0.72, "resetTime": now.Add(95 * time.Minute).Format(time.RFC3339)},
								map[string]any{"bucketId": "gemini-weekly", "displayName": "Weekly", "remainingFraction": 0.84, "resetTime": now.Add(5 * 24 * time.Hour).Format(time.RFC3339)},
							},
						},
						map[string]any{
							"displayName": "Claude & GPT",
							"buckets": []any{
								map[string]any{"bucketId": "3p-5h", "displayName": "5-hour", "remainingFraction": 0.45, "resetTime": now.Add(35 * time.Minute).Format(time.RFC3339)},
								map[string]any{"bucketId": "3p-weekly", "displayName": "Weekly", "remainingFraction": 0.62, "resetTime": now.Add(5 * 24 * time.Hour).Format(time.RFC3339)},
							},
						},
					},
				},
			})
		case "/opencode/usage":
			if tok == "oc-inactive" {
				w.WriteHeader(http.StatusForbidden)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"rolling": map[string]any{"usedPercent": 18, "resetsAt": now.Add(3*time.Hour + 20*time.Minute).Format(time.RFC3339)},
				"weekly":  map[string]any{"usedPercent": 39, "resetsAt": now.Add(4 * 24 * time.Hour).Format(time.RFC3339)},
				"monthly": map[string]any{"usedPercent": 14, "resetsAt": now.Add(19 * 24 * time.Hour).Format(time.RFC3339)},
			})
		default:
			w.WriteHeader(http.StatusUnauthorized)
		}
	}))
	return f
}
