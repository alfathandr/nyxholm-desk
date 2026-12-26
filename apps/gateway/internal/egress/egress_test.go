package egress

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"testing"
	"time"
)

func TestHostAllowed(t *testing.T) {
	p := NewPolicy("*.googleapis.com", "*.r2.cloudflarestorage.com", "api.pwnedpasswords.com", "api.github.com")
	for host, want := range map[string]bool{
		"api.pwnedpasswords.com":       true,
		"gmail.googleapis.com":         true,
		"googleapis.com":               false, // wildcard excludes apex
		"evil-googleapis.com":          false,
		"googleapis.com.evil.example":  false,
		"abc.r2.cloudflarestorage.com": true,
		"169.254.169.254":              false,
		"localhost":                    false,
		"API.GitHub.com.":              true,
	} {
		if got := p.HostAllowed(host); got != want {
			t.Errorf("HostAllowed(%q) = %v, want %v", host, got, want)
		}
	}
}

func TestIPBlocked(t *testing.T) {
	for ip, want := range map[string]bool{
		"127.0.0.1": true, "10.1.2.3": true, "172.16.0.1": true, "192.168.1.1": true,
		"169.254.169.254": true, "100.64.0.1": true, "0.0.0.0": true, "::1": true, "fe80::1": true,
		"fc00::1": true, "::ffff:10.0.0.1": true, "224.0.0.1": true,
		"8.8.8.8": false, "1.1.1.1": false, "2606:4700:4700::1111": false,
	} {
		if got := IPBlocked(netip.MustParseAddr(ip)); got != want {
			t.Errorf("IPBlocked(%s) = %v, want %v", ip, got, want)
		}
	}
}

func TestClientBlocksDisallowedHostAndScheme(t *testing.T) {
	c := NewPolicy("api.github.com").Client(2 * time.Second)
	for _, u := range []string{"https://example.com/", "http://api.github.com/", "https://169.254.169.254/latest/meta-data/", "ftp://api.github.com/"} {
		_, err := c.Get(u)
		if !errors.Is(err, ErrBlocked) {
			t.Errorf("%s: want ErrBlocked, got %v", u, err)
		}
	}
}

func TestClientBlocksPrivateIPEvenIfHostIsAllowListed(t *testing.T) {
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(200) }))
	defer srv.Close()
	// 127.0.0.1 would be "allowed" by host pattern but must be refused at dial time.
	p := NewPolicy("127.0.0.1")
	if _, err := p.Client(2 * time.Second).Get(srv.URL); err == nil {
		t.Fatal("loopback must be blocked at dial time")
	}
}

func TestClientBlocksRedirectToDisallowedHost(t *testing.T) {
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(200) }))
	defer target.Close()
	redir := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, "https://169.254.169.254/", http.StatusFound)
	}))
	defer redir.Close()
	p := NewPolicy().AllowPrivateForTests()
	// allowPrivate skips checks entirely; verify the redirect cap instead, then verify policy path separately.
	loop := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { http.Redirect(w, r, r.URL.String(), http.StatusFound) }))
	defer loop.Close()
	if _, err := p.Client(2 * time.Second).Get(loop.URL); err == nil {
		t.Fatal("redirect loop must be stopped")
	}
	strict := NewPolicy("api.github.com")
	req, _ := http.NewRequest("GET", "https://api.github.com/", nil)
	redirected, _ := http.NewRequest("GET", "https://evil.example/", nil)
	if err := strict.Client(time.Second).CheckRedirect(redirected, []*http.Request{req}); !errors.Is(err, ErrBlocked) {
		t.Fatalf("redirect to disallowed host must be blocked, got %v", err)
	}
}

func TestAllowPrivateForTestsWorks(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte("ok")) }))
	defer srv.Close()
	resp, err := NewPolicy().AllowPrivateForTests().Client(2 * time.Second).Get(srv.URL)
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("test policy must allow loopback: %v", err)
	}
	_ = resp.Body.Close()
}

func TestAnyPublicStillBlocksPrivateAddresses(t *testing.T) {
	p := NewPolicy("*")
	if !p.HostAllowed("rdap.verisign.com") || !p.HostAllowed("fcm.googleapis.com") {
		t.Fatal("any public host is allowed")
	}
	for _, ip := range []string{"127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "192.168.1.1"} {
		if !IPBlocked(netip.MustParseAddr(ip)) {
			t.Errorf("%s must stay blocked", ip)
		}
	}
}
