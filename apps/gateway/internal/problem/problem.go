// Package problem writes RFC 9457 Problem Details responses.
// Internal detail is never sent to the client (blueprint §8.1, §10.2 A10); it only goes to logs with the request id.
package problem

import (
	"encoding/json"
	"net/http"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/requestctx"
)

// Details is the wire format.
type Details struct {
	Type      string `json:"type"`
	Title     string `json:"title"`
	Status    int    `json:"status"`
	Code      string `json:"code"`
	RequestID string `json:"requestId,omitempty"`
}

// Stable machine-readable codes used by the UI.
const (
	CodeNotFound         = "not_found"
	CodeMethodNotAllowed = "method_not_allowed"
	CodeBadRequest       = "bad_request"
	CodeUnauthenticated  = "unauthenticated"
	CodeForbidden        = "forbidden"
	CodeStepUpRequired   = "step_up_required"
	CodeStaleVersion     = "stale_version"
	CodeRateLimited      = "rate_limited"
	CodeTooLarge         = "payload_too_large"
	CodeCrossOrigin      = "cross_origin_denied"
	CodeInternal         = "internal_error"
	CodeUnavailable      = "unavailable"
	CodeLocked           = "temporarily_locked"
)

// Write sends a problem response. title should be a short, generic, non-sensitive phrase.
func Write(w http.ResponseWriter, r *http.Request, status int, code, title string) {
	d := Details{Type: "about:blank", Title: title, Status: status, Code: code}
	if r != nil {
		d.RequestID = requestctx.RequestID(r.Context())
	}
	w.Header().Set("Content-Type", "application/problem+json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(d)
}

// Standard helpers.
func NotFound(w http.ResponseWriter, r *http.Request) {
	Write(w, r, http.StatusNotFound, CodeNotFound, "Not Found")
}
func MethodNotAllowed(w http.ResponseWriter, r *http.Request, allow string) {
	w.Header().Set("Allow", allow)
	Write(w, r, http.StatusMethodNotAllowed, CodeMethodNotAllowed, "Method Not Allowed")
}
func BadRequest(w http.ResponseWriter, r *http.Request) {
	Write(w, r, http.StatusBadRequest, CodeBadRequest, "Bad Request")
}
func Unauthenticated(w http.ResponseWriter, r *http.Request) {
	Write(w, r, http.StatusUnauthorized, CodeUnauthenticated, "Authentication required")
}
func Forbidden(w http.ResponseWriter, r *http.Request) {
	Write(w, r, http.StatusForbidden, CodeForbidden, "Forbidden")
}
func Internal(w http.ResponseWriter, r *http.Request) {
	Write(w, r, http.StatusInternalServerError, CodeInternal, "Internal Server Error")
}
