package problem

import (
	"errors"
	"log/slog"
	"net/http"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/requestctx"
)

// Error is returned by handlers to produce a specific Problem Details response.
type Error struct {
	Status int
	Code   string
	Title  string
}

func (e *Error) Error() string { return e.Code }

// Err builds a handler error.
func Err(status int, code, title string) *Error {
	return &Error{Status: status, Code: code, Title: title}
}

// Common handler errors.
var (
	ErrUnauthenticated = Err(http.StatusUnauthorized, CodeUnauthenticated, "Authentication required")
	ErrForbidden       = Err(http.StatusForbidden, CodeForbidden, "Forbidden")
	ErrNoAccount       = Err(http.StatusConflict, "no_exness_account", "Akun trading Anda belum disiapkan.")
	ErrBadRequest      = Err(http.StatusBadRequest, CodeBadRequest, "Bad Request")
	ErrNotFound        = Err(http.StatusNotFound, CodeNotFound, "Not Found")
	ErrUnavailable     = Err(http.StatusServiceUnavailable, CodeUnavailable, "Service unavailable")
	ErrConflict        = Err(http.StatusConflict, "conflict", "The resource changed")
	ErrTooLarge        = Err(http.StatusRequestEntityTooLarge, CodeTooLarge, "Payload too large")
	ErrBadGateway      = Err(http.StatusBadGateway, "upstream_failed", "The remote host refused or failed the request")
)

// Respond writes err as a problem. Unknown errors become a generic 500 and are logged with the request id.
func Respond(log *slog.Logger) func(w http.ResponseWriter, r *http.Request, err error) {
	return func(w http.ResponseWriter, r *http.Request, err error) {
		var pe *Error
		if errors.As(err, &pe) {
			Write(w, r, pe.Status, pe.Code, pe.Title)
			return
		}
		log.Error("handler error", "request_id", requestctx.RequestID(r.Context()), "err", err)
		Internal(w, r)
	}
}

// RequestError handles malformed requests detected before a handler runs (bad JSON, schema violations).
// The validation message is NOT sent to the client.
func RequestError(log *slog.Logger) func(w http.ResponseWriter, r *http.Request, err error) {
	return func(w http.ResponseWriter, r *http.Request, err error) {
		log.Debug("bad request", "request_id", requestctx.RequestID(r.Context()), "err", err)
		BadRequest(w, r)
	}
}
