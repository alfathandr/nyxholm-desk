// Package pgtest gives every test its own empty PostgreSQL schema.
package pgtest

import (
	"context"
	"crypto/rand"
	"net/url"
	"os"
	"testing"

	"github.com/jackc/pgx/v5"
)

// DefaultURL is the local test database (docs/pengembangan.md); TEST_DATABASE_URL overrides it.
const DefaultURL = "postgresql://uji:uji@127.0.0.1:5433/uji"

// Server returns the URL of a database user that may create schemas and roles.
func Server() string {
	if v := os.Getenv("TEST_DATABASE_URL"); v != "" {
		return v
	}
	return DefaultURL
}

// Exec runs sql as the user of Server.
func Exec(t testing.TB, sql string) {
	t.Helper()
	conn, err := pgx.Connect(context.Background(), Server())
	if err != nil {
		t.Fatalf("test database: %v", err)
	}
	defer func() { _ = conn.Close(context.Background()) }()
	if _, err := conn.Exec(context.Background(), sql); err != nil {
		t.Fatalf("test database: %v", err)
	}
}

// URL creates a schema that is dropped after the test and returns a URL that uses it.
func URL(t testing.TB) string {
	t.Helper()
	schema := "g_" + url.PathEscape(rand.Text()[:20])
	quoted := pgx.Identifier{schema}.Sanitize()
	Exec(t, "CREATE SCHEMA "+quoted)
	t.Cleanup(func() { Exec(t, "DROP SCHEMA "+quoted+" CASCADE") })
	u, err := url.Parse(Server())
	if err != nil {
		t.Fatal(err)
	}
	q := u.Query()
	q.Set("search_path", quoted)
	u.RawQuery = q.Encode()
	return u.String()
}
