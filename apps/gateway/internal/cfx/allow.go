// Package cfx is the Cloudflare integration (blueprint §7.3). The gateway holds the API tokens and forwards a fixed set of
// calls to api.cloudflare.com; everything else (zone deletion, membership, tunnel tokens, billing, …) is refused here,
// so a compromised browser session cannot do more than the product's own screens can.
package cfx

import (
	"net/http"
	"regexp"
)

const (
	id  = `[A-Za-z0-9_-]{1,64}`
	hex = `[a-f0-9]{32}`
)

type rule struct {
	re      *regexp.Regexp
	methods map[string]bool
}

func r(pattern string, methods ...string) rule {
	m := map[string]bool{}
	for _, x := range methods {
		m[x] = true
	}
	return rule{re: regexp.MustCompile("^" + pattern + "$"), methods: m}
}

var (
	rd = []string{http.MethodGet}
)

// allowed lists every proxied endpoint (path below /client/v4) with its permitted methods.
var allowed = []rule{
	r(`/user/tokens/verify`, rd...),
	r(`/accounts`, rd...),
	r(`/graphql`, http.MethodPost), // analytics (CF-10); query text only, read-only by nature
	// Zones: read + the settings the UI edits. No create/delete/transfer.
	r(`/zones`, rd...),
	r(`/zones/`+hex, rd...),
	r(`/zones/`+hex+`/settings`, rd...),
	r(`/zones/`+hex+`/settings/(ssl|always_use_https|min_tls_version|development_mode|security_header|automatic_https_rewrites|tls_1_3)`, http.MethodGet, http.MethodPatch),
	r(`/zones/`+hex+`/purge_cache`, http.MethodPost),
	r(`/zones/`+hex+`/ssl/certificate_packs`, rd...),
	// DNS (CF-03)
	r(`/zones/`+hex+`/dns_records`, http.MethodGet, http.MethodPost),
	r(`/zones/`+hex+`/dns_records/`+hex, http.MethodGet, http.MethodPut, http.MethodPatch, http.MethodDelete),
	r(`/zones/`+hex+`/dns_records/export`, rd...),
	r(`/zones/`+hex+`/dns_records/import`, http.MethodPost),
	// Email Routing (CF-06)
	r(`/zones/`+hex+`/email/routing`, rd...),
	r(`/zones/`+hex+`/email/routing/rules`, http.MethodGet, http.MethodPost),
	r(`/zones/`+hex+`/email/routing/rules/catch_all`, http.MethodGet, http.MethodPut),
	r(`/zones/`+hex+`/email/routing/rules/`+id, http.MethodPut, http.MethodDelete),
	// Rules (CF-09)
	r(`/zones/`+hex+`/rulesets`, rd...),
	r(`/zones/`+hex+`/rulesets/`+hex, http.MethodGet, http.MethodPut),
	r(`/zones/`+hex+`/pagerules`, http.MethodGet, http.MethodPost),
	r(`/zones/`+hex+`/pagerules/`+hex, http.MethodGet, http.MethodPut, http.MethodDelete),
	// Account scoped
	r(`/accounts/`+hex+`/email/routing/addresses`, http.MethodGet, http.MethodPost),
	r(`/accounts/`+hex+`/email/routing/addresses/`+id, http.MethodDelete),
	r(`/accounts/`+hex+`/r2/buckets`, http.MethodGet, http.MethodPost),
	r(`/accounts/`+hex+`/r2/buckets/`+id, http.MethodGet, http.MethodDelete),
	r(`/accounts/`+hex+`/r2/buckets/`+id+`/(cors|lifecycle)`, http.MethodGet, http.MethodPut, http.MethodDelete),
	r(`/accounts/`+hex+`/r2/buckets/`+id+`/domains/managed`, http.MethodGet, http.MethodPut),
	r(`/accounts/`+hex+`/r2/buckets/`+id+`/domains/custom`, http.MethodGet, http.MethodPost),
	r(`/accounts/`+hex+`/r2/buckets/`+id+`/domains/custom/[A-Za-z0-9.-]{3,253}`, http.MethodGet, http.MethodPut, http.MethodDelete),
	r(`/accounts/`+hex+`/cfd_tunnel`, rd...),
	r(`/accounts/`+hex+`/cfd_tunnel/`+id, rd...),
	r(`/accounts/`+hex+`/cfd_tunnel/`+id+`/configurations`, rd...),
	r(`/accounts/`+hex+`/workers/scripts`, rd...),
	r(`/accounts/`+hex+`/pages/projects`, rd...),
	r(`/accounts/`+hex+`/pages/projects/`+id, rd...),
	r(`/accounts/`+hex+`/pages/projects/`+id+`/deployments`, rd...),
}

// Allowed reports whether method+path (relative to /client/v4, no query) may be proxied.
func Allowed(method, path string) bool {
	for _, a := range allowed {
		if a.re.MatchString(path) {
			return a.methods[method]
		}
	}
	return false
}

// Destructive reports whether the call deletes something (step-up required, CF-04).
func Destructive(method, path string) bool {
	return method == http.MethodDelete
}

var dnsPath = regexp.MustCompile(`^/zones/` + hex + `/dns_records(/` + hex + `)?$`)

// IsDNSWrite reports whether this is a DNS record change (recorded in the audit log with type/name/content, CF-04).
func IsDNSWrite(method, path string) bool {
	return method != http.MethodGet && dnsPath.MatchString(path)
}
