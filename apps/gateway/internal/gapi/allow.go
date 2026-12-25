// Package gapi forwards a fixed allowlist of Google API calls (Calendar, Tasks, Drive files, Gmail, People) using the OAuth
// tokens held by the gateway. The browser never sees a Google token, and only endpoints the product's screens need are reachable.
package gapi

import (
	"net/http"
	"regexp"
)

// Products.
const (
	Calendar = "calendar"
	Tasks    = "tasks"
	Drive    = "drive"
	Upload   = "upload" // Drive multipart upload
	Gmail    = "gmail"
	People   = "people"
)

const (
	gid  = `[A-Za-z0-9_@.%#~=-]{1,256}`
	mid  = `[A-Za-z0-9_-]{1,128}`
	getM = http.MethodGet
)

type rule struct {
	re      *regexp.Regexp
	methods map[string]bool
	stepUp  map[string]bool
}

func r(pattern string, methods ...string) rule {
	m := map[string]bool{}
	for _, x := range methods {
		m[x] = true
	}
	return rule{re: regexp.MustCompile("^" + pattern + "$"), methods: m}
}

func (x rule) su(methods ...string) rule {
	x.stepUp = map[string]bool{}
	for _, m := range methods {
		x.stepUp[m] = true
	}
	return x
}

var (
	post   = http.MethodPost
	put    = http.MethodPut
	patch  = http.MethodPatch
	del    = http.MethodDelete
	allows = map[string][]rule{
		Calendar: {
			r(`/users/me/calendarList`, getM),
			r(`/users/me/calendarList/`+gid, getM, patch),
			r(`/calendars/`+gid+`/events`, getM, post),
			r(`/calendars/`+gid+`/events/`+gid, getM, put, patch, del),
			r(`/calendars/`+gid+`/events/`+gid+`/instances`, getM),
			r(`/calendars/`+gid+`/events/`+gid+`/move`, post),
			r(`/calendars/`+gid+`/events/watch`, post),
			r(`/channels/stop`, post),
			r(`/freeBusy`, post),
			r(`/colors`, getM),
		},
		Tasks: {
			r(`/users/@me/lists`, getM, post),
			r(`/users/@me/lists/`+gid, getM, patch, del),
			r(`/lists/`+gid+`/tasks`, getM, post),
			r(`/lists/`+gid+`/tasks/`+gid, getM, patch, del),
			r(`/lists/`+gid+`/tasks/`+gid+`/move`, post),
			r(`/lists/`+gid+`/clear`, post),
		},
		// Notes (drive.file): the scope itself limits Nyxholm to files it created.
		Drive: {
			r(`/files`, getM, post),
			r(`/files/`+gid, getM, patch, del),
			r(`/files/`+gid+`/revisions`, getM),
			r(`/files/`+gid+`/revisions/`+gid, getM),
		},
		Upload: {
			r(`/files`, post),
			r(`/files/`+gid, patch),
		},
		Gmail: {
			r(`/users/me/profile`, getM),
			r(`/users/me/labels`, getM, post),
			r(`/users/me/labels/`+mid, getM, put, patch, del),
			r(`/users/me/threads`, getM),
			r(`/users/me/threads/`+mid, getM, del).su(del),
			r(`/users/me/threads/`+mid+`/(modify|trash|untrash)`, post),
			r(`/users/me/messages`, getM, post),
			r(`/users/me/messages/`+mid, getM, del).su(del),
			r(`/users/me/messages/`+mid+`/(modify|trash|untrash)`, post),
			r(`/users/me/messages/`+mid+`/attachments/`+gid, getM),
			r(`/users/me/messages/send`, post),
			r(`/users/me/messages/batchModify`, post),
			r(`/users/me/messages/batchDelete`, post).su(post),
			r(`/users/me/drafts`, getM, post),
			r(`/users/me/drafts/`+mid, getM, put, del),
			r(`/users/me/drafts/send`, post),
			r(`/users/me/history`, getM),
			r(`/users/me/(watch|stop)`, post),
			r(`/users/me/settings/filters`, getM, post),
			r(`/users/me/settings/filters/`+mid, getM, del),
			r(`/users/me/settings/sendAs`, getM),
			r(`/users/me/settings/sendAs/`+gid, getM, patch),
			r(`/users/me/settings/vacation`, getM, put),
			r(`/users/me/settings/(forwardingAddresses|autoForwarding|imap|pop|delegates)`, getM),
		},
		People: {
			r(`/people:searchContacts`, getM),
			r(`/otherContacts:search`, getM),
			r(`/people/me/connections`, getM),
		},
	}
)

// Match reports whether product+method+path may be proxied and whether it needs step-up.
func Match(product, method, path string) (allowed, stepUp bool) {
	// Several rules can match one path (e.g. messages/send vs messages/{id}); any rule that allows the method wins.
	for _, x := range allows[product] {
		if x.re.MatchString(path) && x.methods[method] {
			return true, x.stepUp[method]
		}
	}
	return false, false
}

// AccountKind returns which kind of account serves a product: "primary" (planner) or "mail".
func AccountKind(product string) string {
	switch product {
	case Calendar, Tasks, Drive, Upload:
		return "primary"
	}
	return "mail"
}
