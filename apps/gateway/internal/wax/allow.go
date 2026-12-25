package wax

import (
	"net/http"
	"regexp"
	"strings"
)

// The OpenWA API surface Nyxholm may use (WA-xx). Everything else is refused. Paths are relative to the instance root.
var allowRe = regexp.MustCompile(`^/api/(?:health|auth/validate|search|webhooks/delivery-failures|media/[A-Za-z0-9_.:-]{1,200}|sessions(?:/[A-Za-z0-9_.:-]{1,100}(?:/[A-Za-z0-9_.:@%/-]{0,300})?)?)$`)

// Allowed reports whether a call may be forwarded to OpenWA.
func Allowed(method, path string) bool {
	switch method {
	case http.MethodGet, http.MethodPost, http.MethodPut, http.MethodPatch, http.MethodDelete:
	default:
		return false
	}
	if strings.Contains(path, "..") || strings.Contains(path, "//") || !allowRe.MatchString(path) {
		return false
	}
	// Webhook management is done by the gateway itself, never through the proxy (it would let the browser point webhooks elsewhere).
	if strings.Contains(path, "/webhooks") && path != "/api/webhooks/delivery-failures" {
		return false
	}
	return true
}

// StepUp reports whether a call changes the connection or the session itself and therefore needs a recent step-up (WA-03).
func StepUp(method, path string) bool {
	switch {
	case method == http.MethodPost && path == "/api/sessions":
		return true
	case method == http.MethodDelete && regexp.MustCompile(`^/api/sessions/[^/]+$`).MatchString(path):
		return true
	case method == http.MethodPost && regexp.MustCompile(`^/api/sessions/[^/]+/(logout|force-kill)$`).MatchString(path):
		return true
	}
	return false
}

var sendRe = regexp.MustCompile(`^/api/sessions/[^/]+/messages(?:/[^/]+/forward)?$`)

// IsSend reports whether a call sends a message (rate limited, WA-46).
func IsSend(method, path string) bool { return method == http.MethodPost && sendRe.MatchString(path) }
