package googleauth

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync"
	"testing"
	"time"

	"golang.org/x/oauth2"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
)

type fakeGoogle struct {
	mu        sync.Mutex
	srv       *httptest.Server
	tokenForm url.Values
	revoked   []string
	scope     string
	refresh   string
	idEmail   string
	exchanges int
}

func newGoogle(t *testing.T) *fakeGoogle {
	g := &fakeGoogle{scope: "openid email profile " + ScopeDriveAppData, refresh: "1//refresh-token-value", idEmail: "alfathandr@gmail.com"}
	g.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		g.mu.Lock()
		defer g.mu.Unlock()
		_ = r.ParseForm()
		switch r.URL.Path {
		case "/token":
			g.tokenForm = r.PostForm
			g.exchanges++
			if r.PostForm.Get("code") == "bad" {
				w.WriteHeader(400)
				_, _ = w.Write([]byte(`{"error":"invalid_grant"}`))
				return
			}
			w.Header().Set("Content-Type", "application/json")
			resp := map[string]any{"access_token": "ya29.access", "token_type": "Bearer", "expires_in": 3600, "scope": g.scope, "id_token": "id-token-for-" + g.idEmail}
			if g.refresh != "" {
				resp["refresh_token"] = g.refresh
			}
			_ = json.NewEncoder(w).Encode(resp)
		case "/revoke":
			g.revoked = append(g.revoked, r.PostForm.Get("token"))
			w.WriteHeader(200)
		default:
			w.WriteHeader(404)
		}
	}))
	t.Cleanup(g.srv.Close)
	return g
}

type fakeVerifier struct{ verified bool }

func (f fakeVerifier) Verify(_ context.Context, raw, aud string) (string, bool, error) {
	if aud != "client-id" || !strings.HasPrefix(raw, "id-token-for-") {
		return "", false, errors.New("bad token")
	}
	return strings.TrimPrefix(raw, "id-token-for-"), f.verified, nil
}

func newFlow(g *fakeGoogle, verified bool) *Flow {
	f := New(Config{
		ClientID: "client-id", ClientSecret: "client-secret", RedirectURL: "https://app.alfathandr.tech/v1/integrations/google/callback",
		AllowedEmail: "alfathandr@gmail.com",
		Endpoint:     &oauth2.Endpoint{AuthURL: g.srv.URL + "/auth", TokenURL: g.srv.URL + "/token"},
		RevokeURL:    g.srv.URL + "/revoke",
	}, egress.NewPolicy().AllowPrivateForTests().Client(5*time.Second), fakeVerifier{verified: verified})
	return f
}

func stateOf(t *testing.T, authURL string) (state string, q url.Values) {
	t.Helper()
	u, err := url.Parse(authURL)
	if err != nil {
		t.Fatal(err)
	}
	q = u.Query()
	return q.Get("state"), q
}

func TestStartBuildsAuthorizationURLWithPKCEOfflineAndScopes(t *testing.T) {
	g := newGoogle(t)
	f := newFlow(g, true)
	u, err := f.Start()
	if err != nil {
		t.Fatal(err)
	}
	state, q := stateOf(t, u)
	if state == "" || len(state) < 40 {
		t.Fatalf("state must be long and random: %q", state)
	}
	if q.Get("code_challenge_method") != "S256" || q.Get("code_challenge") == "" {
		t.Fatal("PKCE S256 required")
	}
	if q.Get("access_type") != "offline" || q.Get("prompt") != "consent" || q.Get("login_hint") != "alfathandr@gmail.com" {
		t.Fatalf("offline/consent/login_hint: %v", q)
	}
	if got := q.Get("scope"); got != strings.Join(PrimaryScopes, " ") {
		t.Fatalf("scope = %q", got)
	}
	if q.Get("redirect_uri") != "https://app.alfathandr.tech/v1/integrations/google/callback" || q.Get("client_secret") != "" {
		t.Fatal("redirect uri must be the app origin and the client secret must never be in the URL")
	}
}

func TestCompleteHappyPathVerifiesPKCEAndReturnsRefreshToken(t *testing.T) {
	g := newGoogle(t)
	f := newFlow(g, true)
	u, _ := f.Start()
	state, q := stateOf(t, u)
	res, err := f.Complete(context.Background(), "good", state)
	if err != nil {
		t.Fatal(err)
	}
	if res.RefreshToken != "1//refresh-token-value" || res.Email != "alfathandr@gmail.com" || !contains(res.Scopes, ScopeDriveAppData) {
		t.Fatalf("result: %+v", res)
	}
	// The verifier sent to the token endpoint must hash to the challenge sent to the authorization endpoint.
	sum := sha256.Sum256([]byte(g.tokenForm.Get("code_verifier")))
	if base64.RawURLEncoding.EncodeToString(sum[:]) != q.Get("code_challenge") {
		t.Fatal("PKCE verifier does not match the challenge")
	}
}

func TestStateIsSingleUseExpiresAndBounded(t *testing.T) {
	g := newGoogle(t)
	f := newFlow(g, true)
	u, _ := f.Start()
	state, _ := stateOf(t, u)
	if _, err := f.Complete(context.Background(), "good", state); err != nil {
		t.Fatal(err)
	}
	if _, err := f.Complete(context.Background(), "good", state); !errors.Is(err, ErrState) {
		t.Fatal("state must be single use")
	}
	if _, err := f.Complete(context.Background(), "good", "forged"); !errors.Is(err, ErrState) {
		t.Fatal("unknown state")
	}
	u, _ = f.Start()
	state, _ = stateOf(t, u)
	f.now = func() time.Time { return time.Now().Add(11 * time.Minute) }
	if _, err := f.Complete(context.Background(), "good", state); !errors.Is(err, ErrState) {
		t.Fatal("expired state")
	}
	f.now = time.Now
	var err error
	for i := 0; i < maxPending+2; i++ {
		_, err = f.Start()
	}
	if !errors.Is(err, ErrState) {
		t.Fatal("pending states must be bounded")
	}
	if g.exchanges != 1 {
		t.Fatalf("invalid states must not reach the token endpoint (exchanges=%d)", g.exchanges)
	}
}

func TestStateIsConsumedEvenWhenExchangeFails(t *testing.T) {
	g := newGoogle(t)
	f := newFlow(g, true)
	u, _ := f.Start()
	state, _ := stateOf(t, u)
	if _, err := f.Complete(context.Background(), "bad", state); !errors.Is(err, ErrExchange) {
		t.Fatalf("got %v", err)
	}
	if _, err := f.Complete(context.Background(), "good", state); !errors.Is(err, ErrState) {
		t.Fatal("a failed attempt must still consume the state")
	}
}

func TestRejectsWrongAccountUnverifiedEmailMissingScopeAndRevokesTheGrant(t *testing.T) {
	cases := map[string]struct {
		mutate   func(*fakeGoogle)
		verified bool
		want     error
	}{
		"stranger's account":      {func(g *fakeGoogle) { g.idEmail = "stranger@example.com" }, true, ErrAccount},
		"unverified email":        {func(g *fakeGoogle) {}, false, ErrAccount},
		"drive scope not granted": {func(g *fakeGoogle) { g.scope = "openid email profile" }, true, ErrScope},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			g := newGoogle(t)
			c.mutate(g)
			f := newFlow(g, c.verified)
			u, _ := f.Start()
			state, _ := stateOf(t, u)
			if _, err := f.Complete(context.Background(), "good", state); !errors.Is(err, c.want) {
				t.Fatalf("got %v, want %v", err, c.want)
			}
			if len(g.revoked) != 1 || g.revoked[0] != "1//refresh-token-value" {
				t.Fatalf("the unwanted grant must be revoked at Google: %v", g.revoked)
			}
		})
	}
}

func TestMissingRefreshTokenIsAnError(t *testing.T) {
	g := newGoogle(t)
	g.refresh = ""
	f := newFlow(g, true)
	u, _ := f.Start()
	state, _ := stateOf(t, u)
	if _, err := f.Complete(context.Background(), "good", state); !errors.Is(err, ErrNoRefresh) {
		t.Fatalf("got %v", err)
	}
}

func TestRevoke(t *testing.T) {
	g := newGoogle(t)
	f := newFlow(g, true)
	if err := f.Revoke(context.Background(), "1//tok"); err != nil || g.revoked[0] != "1//tok" {
		t.Fatalf("revoke: %v %v", err, g.revoked)
	}
	g.srv.Close()
	if err := f.Revoke(context.Background(), "x"); err == nil {
		t.Fatal("transport errors must surface")
	}
	f.RevokeQuietly(context.Background(), "", "") // no panic
}

func TestClientRefreshesAccessTokenFromRefreshToken(t *testing.T) {
	g := newGoogle(t)
	f := newFlow(g, true)
	api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer ya29.access" {
			w.WriteHeader(401)
			return
		}
		w.WriteHeader(204)
	}))
	defer api.Close()
	resp, err := f.Client(context.Background(), "1//refresh").Get(api.URL)
	if err != nil || resp.StatusCode != 204 {
		t.Fatalf("authorised call: %v %v", resp, err)
	}
	if g.tokenForm.Get("grant_type") != "refresh_token" || g.tokenForm.Get("refresh_token") != "1//refresh" {
		t.Fatalf("must refresh with the stored refresh token: %v", g.tokenForm)
	}
}
