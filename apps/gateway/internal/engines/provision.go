package engines

import (
	"context"
	"crypto/hmac"
	"crypto/pbkdf2"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"errors"
	"fmt"
	"net/url"

	"github.com/jackc/pgx/v5"
)

// provision creates the schema and the database user of one engine, or gives the user its password again. It is
// safe to repeat. The provisioning user may create roles and schemas but reads neither the gateway's schema nor
// the engines' tables.
func provision(ctx context.Context, adminURL, name, password string) error {
	conn, err := pgx.Connect(ctx, adminURL)
	if err != nil {
		return errors.New("engines: cannot connect to provision a schema") // the error may quote the URL
	}
	defer func() { _ = conn.Close(context.WithoutCancel(ctx)) }()
	verifier, err := scramVerifier(password)
	if err != nil {
		return err
	}
	role := pgx.Identifier{name}.Sanitize()
	database := pgx.Identifier{conn.Config().Database}.Sanitize()
	return pgx.BeginFunc(ctx, conn, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx, `SELECT pg_advisory_xact_lock(hashtextextended('nyxholm-provision', 0))`); err != nil {
			return err
		}
		var exists bool
		if err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = $1)`, name).Scan(&exists); err != nil {
			return err
		}
		var steps []string
		if !exists {
			steps = append(steps, "CREATE ROLE "+role)
		}
		steps = append(steps,
			fmt.Sprintf("ALTER ROLE %s LOGIN CONNECTION LIMIT 25 PASSWORD '%s'", role, verifier),
			fmt.Sprintf("GRANT CONNECT ON DATABASE %s TO %s", database, role),
			fmt.Sprintf("GRANT %s TO CURRENT_USER WITH SET TRUE, INHERIT FALSE", role),
			fmt.Sprintf("CREATE SCHEMA IF NOT EXISTS %s AUTHORIZATION %s", role, role),
			fmt.Sprintf("REVOKE SET OPTION FOR %s FROM CURRENT_USER", role),
			fmt.Sprintf("ALTER ROLE %s IN DATABASE %s SET search_path = %s", role, database, role))
		for i, sql := range steps {
			if _, err := tx.Exec(ctx, sql); err != nil {
				return fmt.Errorf("engines: provision step %d of %s: %w", i, name, err)
			}
		}
		return nil
	})
}

// deprovision drops the schema and the database user of one engine. It is safe to repeat.
func deprovision(ctx context.Context, adminURL, name string) error {
	conn, err := pgx.Connect(ctx, adminURL)
	if err != nil {
		return errors.New("engines: cannot connect to drop a schema") // the error may quote the URL
	}
	defer func() { _ = conn.Close(context.WithoutCancel(ctx)) }()
	role := pgx.Identifier{name}.Sanitize()
	return pgx.BeginFunc(ctx, conn, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx, `SELECT pg_advisory_xact_lock(hashtextextended('nyxholm-provision', 0))`); err != nil {
			return err
		}
		var exists bool
		if err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = $1)`, name).Scan(&exists); err != nil || !exists {
			return err
		}
		for i, sql := range []string{
			"SET LOCAL lock_timeout = '3s'", // a session of the engine that still ends must not hold up the supervisor
			fmt.Sprintf("GRANT %s TO CURRENT_USER WITH INHERIT TRUE", role),
			fmt.Sprintf("DROP SCHEMA IF EXISTS %s CASCADE", role),
			fmt.Sprintf("DROP OWNED BY %s", role),
			fmt.Sprintf("DROP ROLE %s", role),
		} {
			if _, err := tx.Exec(ctx, sql); err != nil {
				return fmt.Errorf("engines: removal step %d of %s: %w", i, name, err)
			}
		}
		return nil
	})
}

// scramVerifier hashes a password the way PostgreSQL stores it, so the password itself never reaches a server log.
func scramVerifier(password string) (string, error) {
	const rounds = 4096
	salt := make([]byte, 16)
	_, _ = rand.Read(salt)
	salted, err := pbkdf2.Key(sha256.New, password, salt, rounds, sha256.Size)
	if err != nil {
		return "", err
	}
	stored := sha256.Sum256(mac(salted, "Client Key"))
	b64 := base64.StdEncoding.EncodeToString
	return fmt.Sprintf("SCRAM-SHA-256$%d:%s$%s:%s", rounds, b64(salt), b64(stored[:]), b64(mac(salted, "Server Key"))), nil
}

func mac(key []byte, text string) []byte {
	h := hmac.New(sha256.New, key)
	h.Write([]byte(text))
	return h.Sum(nil)
}

// engineURL is adminURL with the user and password of one engine.
func engineURL(adminURL, name, password string) (string, error) {
	u, err := url.Parse(adminURL)
	if err != nil || u.Host == "" {
		return "", errors.New("engines: the provisioning URL is not a postgresql:// URL")
	}
	u.User = url.UserPassword(name, password)
	return u.String(), nil
}
