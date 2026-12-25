// Package ghx is the GitHub integration (blueprint §7.8). The gateway holds fine-grained personal access tokens and forwards a fixed
// set of calls to api.github.com; everything else is refused, so a compromised browser session cannot do more than the screens can.
package ghx

import (
	"net/http"
	"regexp"
)

const (
	owner = `[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})`
	name  = `[A-Za-z0-9._-]{1,100}`
	num   = `[0-9]{1,18}`
	ref   = `[A-Za-z0-9._/@~^-]{1,200}`
	// file path inside a repository (decoded): any printable character except ? # \ ; ".." segments are rejected separately.
	fpath = `[^\x00-\x1f?#\\]{1,400}`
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

var rd = []string{http.MethodGet}

var repo = `/repos/` + owner + `/` + name

// allowed lists every proxied endpoint (path below the API root) with its permitted methods.
var allowed = []rule{
	r(`/user`, rd...),
	r(`/user/repos`, http.MethodGet, http.MethodPost), // POST = create repository (step-up)
	r(`/user/starred`, rd...),
	r(`/user/starred/`+owner+`/`+name, http.MethodGet, http.MethodPut, http.MethodDelete),
	r(`/orgs/`+owner+`/repos`, rd...),
	r(repo, rd...),
	r(repo+`/commits`, rd...),
	r(repo+`/commits/`+ref, rd...),
	r(repo+`/commits/`+ref+`/check-runs`, rd...),
	r(repo+`/commits/`+ref+`/status`, rd...),
	r(repo+`/actions/workflows`, rd...),
	r(repo+`/actions/workflows/`+num+`/dispatches`, http.MethodPost),
	r(repo+`/actions/workflows/[A-Za-z0-9._-]{1,100}/dispatches`, http.MethodPost),
	r(repo+`/actions/runs`, rd...),
	r(repo+`/actions/runs/`+num, rd...),
	r(repo+`/actions/runs/`+num+`/jobs`, rd...),
	r(repo+`/actions/runs/`+num+`/rerun`, http.MethodPost),
	r(repo+`/actions/runs/`+num+`/rerun-failed-jobs`, http.MethodPost),
	r(repo+`/actions/runs/`+num+`/cancel`, http.MethodPost),
	r(repo+`/actions/jobs/`+num+`/logs`, rd...),
	r(repo+`/actions/jobs/`+num+`/rerun`, http.MethodPost),
	r(repo+`/branches`, rd...),
	r(repo+`/branches/`+ref, rd...),
	r(repo+`/compare/`+ref, rd...),
	r(repo+`/readme`, rd...),
	r(repo+`/contents`, rd...),
	r(repo+`/contents/`+fpath, rd...),
	r(repo+`/git/trees/`+ref, rd...),
	r(repo+`/pulls`, http.MethodGet, http.MethodPost),
	r(repo+`/pulls/`+num, http.MethodGet, http.MethodPatch), // PATCH = close/reopen/edit
	r(repo+`/pulls/`+num+`/merge`, http.MethodPut),          // step-up
	r(repo+`/pulls/`+num+`/files`, rd...),
	r(repo+`/pulls/`+num+`/commits`, rd...),
	r(repo+`/issues/`+num+`/comments`, http.MethodGet, http.MethodPost),
	r(repo+`/releases`, rd...),
	r(repo+`/releases/latest`, rd...),
	r(repo+`/languages`, rd...),
}

var (
	dotdot = regexp.MustCompile(`(^|/)\.\.(/|$)|//`)
	// secret-looking files are never readable through the proxy, even though the contents endpoint is allowed (.env.example etc. are fine).
	secretFile = regexp.MustCompile(`(?i)(^|/)(\.env(\.[^/]*)?|[^/]*\.(pem|key|p12|pfx)|id_(rsa|ed25519|ecdsa)|\.npmrc|\.netrc)$`)
	safeEnv    = regexp.MustCompile(`(?i)\.env\.(example|sample|template|dist)$`)
)

// Allowed reports whether a call may be forwarded.
func Allowed(method, path string) bool {
	if dotdot.MatchString(path) || (secretFile.MatchString(path) && !safeEnv.MatchString(path)) {
		return false
	}
	for _, a := range allowed {
		if a.re.MatchString(path) && a.methods[method] {
			return true
		}
	}
	return false
}

var (
	mergeRe  = regexp.MustCompile(`^` + repo + `/pulls/` + num + `/merge$`)
	createRe = regexp.MustCompile(`^/user/repos$`)
)

// StepUp reports whether the call is hard to undo and therefore needs a recent step-up: merging a pull request and creating a repository.
func StepUp(method, path string) bool {
	return (method == http.MethodPut && mergeRe.MatchString(path)) || (method == http.MethodPost && createRe.MatchString(path))
}

// Mutating reports whether the call changes anything on GitHub (audited).
func Mutating(method string) bool { return method != http.MethodGet && method != http.MethodHead }

var logsRe = regexp.MustCompile(`/actions/jobs/[0-9]+/logs$`)

// IsLogs reports whether the path returns job logs (answered with a redirect to a signed download URL).
func IsLogs(path string) bool { return logsRe.MatchString(path) }
