// Package owner carries whose trading engine and Exness accounts a request works on.
//
// The owner is set from the session, from the token of a calling engine, or by the server itself. It never comes
// from a request parameter, except in the read-only admin view of server/trading_users.go.
package owner

import "context"

type key struct{}
type accountKey struct{}

// With returns ctx for the engine of userID.
func With(ctx context.Context, userID string) context.Context {
	return context.WithValue(ctx, key{}, userID)
}

// From returns the user id, or "" when nobody was set. "" owns nothing.
func From(ctx context.Context) string {
	id, _ := ctx.Value(key{}).(string)
	return id
}

// WithAccount returns ctx scoped to a specific Exness account ID of the owner.
func WithAccount(ctx context.Context, accountID string) context.Context {
	return context.WithValue(ctx, accountKey{}, accountID)
}

// AccountFrom returns the Exness account ID in ctx, or "" when not specified.
func AccountFrom(ctx context.Context) string {
	id, _ := ctx.Value(accountKey{}).(string)
	return id
}
