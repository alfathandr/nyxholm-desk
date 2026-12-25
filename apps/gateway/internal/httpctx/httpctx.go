// Package httpctx exposes the raw request and response writer to strict (generated) handlers,
// which only receive a context. Needed for cookies, client IP and WebAuthn payloads.
package httpctx

import (
	"context"
	"net/http"
)

type key int

const (
	reqKey key = iota + 1
	rwKey
)

// With stores r and w in ctx.
func With(ctx context.Context, r *http.Request, w http.ResponseWriter) context.Context {
	return context.WithValue(context.WithValue(ctx, reqKey, r), rwKey, w)
}

// Request returns the request stored by With (nil if absent).
func Request(ctx context.Context) *http.Request {
	r, _ := ctx.Value(reqKey).(*http.Request)
	return r
}

// Writer returns the ResponseWriter stored by With (nil if absent).
func Writer(ctx context.Context) http.ResponseWriter {
	w, _ := ctx.Value(rwKey).(http.ResponseWriter)
	return w
}

// Middleware stores the request/response on the context for downstream handlers.
func Middleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		next.ServeHTTP(w, r.WithContext(With(r.Context(), r, w)))
	})
}
