package store

import (
	"context"
	"testing"
	"time"
)

// A transaction that reads before it writes must wait for a concurrent writer, not fail with SQLITE_BUSY_SNAPSHOT.
func TestTxReadThenWriteSurvivesConcurrentWriter(t *testing.T) {
	ctx := context.Background()
	s, err := Open(ctx, t.TempDir()+"/g.db")
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	if _, err := s.DB.ExecContext(ctx, `CREATE TABLE uji (n INTEGER)`); err != nil {
		t.Fatal(err)
	}
	other := make(chan error, 1)
	tx, err := s.DB.BeginTx(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	var n int
	if err := tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM uji`).Scan(&n); err != nil {
		t.Fatal(err)
	}
	go func() {
		_, err := s.DB.ExecContext(ctx, `INSERT INTO uji VALUES (1)`)
		other <- err
	}()
	time.Sleep(100 * time.Millisecond)
	if _, err := tx.ExecContext(ctx, `INSERT INTO uji VALUES (2)`); err != nil {
		t.Fatalf("write after read: %v", err)
	}
	if err := tx.Commit(); err != nil {
		t.Fatal(err)
	}
	if err := <-other; err != nil {
		t.Fatalf("concurrent writer: %v", err)
	}
}
