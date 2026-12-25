// Package server assembles the /v1 handler: Access gate -> request/response context -> OpenAPI
// request validation -> generated strict handler with per-operation session/step-up gates.
package server

import (
	"context"
	"log/slog"
	"net/http"

	"github.com/getkin/kin-openapi/openapi3filter"
	nethttpmw "github.com/oapi-codegen/nethttp-middleware"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

// Server implements api.StrictServerInterface by composing feature handlers.
type Server struct {
	*auth.Handlers
	*Features
}

var _ api.StrictServerInterface = Server{}

// NewV1 returns the handler to mount at /v1/.
func NewV1(svc *auth.Service, feat *Features, log *slog.Logger) (http.Handler, error) {
	swagger, err := api.GetSpec()
	if err != nil {
		return nil, err
	}
	swagger.Servers = nil // match paths regardless of host (app/app-dev/localhost)

	validator := nethttpmw.OapiRequestValidatorWithOptions(swagger, &nethttpmw.Options{
		// Authentication is enforced by OperationGate (deny-by-default); the validator only checks shape.
		Options:               openapi3filter.Options{AuthenticationFunc: openapi3filter.NoopAuthenticationFunc},
		SilenceServersWarning: true,
		Prefix:                "/v1", // paths in the spec are relative to the /v1 server URL
		ErrorHandlerWithOpts: func(_ context.Context, err error, w http.ResponseWriter, r *http.Request, opts nethttpmw.ErrorHandlerOpts) {
			log.Debug("request validation failed", "path", r.URL.Path, "reason", err.Error()) // never sent to the client
			switch opts.StatusCode {
			case http.StatusNotFound:
				problem.NotFound(w, r)
			case http.StatusMethodNotAllowed:
				problem.MethodNotAllowed(w, r, "")
			default:
				problem.BadRequest(w, r)
			}
		},
	})

	strict := api.NewStrictHandlerWithOptions(Server{Handlers: &auth.Handlers{Service: svc}, Features: feat}, []api.StrictMiddlewareFunc{svc.OperationGate}, api.StrictHTTPServerOptions{
		RequestErrorHandlerFunc:  problem.RequestError(log),
		ResponseErrorHandlerFunc: problem.Respond(log),
	})

	// Anything under /v1/ that the spec does not define is denied with a JSON problem.
	mux := http.NewServeMux()
	mux.HandleFunc("/v1/", problem.NotFound)

	return api.HandlerWithOptions(strict, api.StdHTTPServerOptions{
		BaseURL:    "/v1",
		BaseRouter: mux,
		Middlewares: []api.MiddlewareFunc{
			func(next http.Handler) http.Handler { return svc.AccessGate(next) },
			httpctx.Middleware,
			validator,
		},
		ErrorHandlerFunc: problem.RequestError(log),
	}), nil
}
