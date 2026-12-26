package store

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/pgtest"
)

func open(t *testing.T) *Store {
	t.Helper()
	s, err := Open(context.Background(), pgtest.URL(t))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = s.Close() })
	return s
}

func TestOpenMigratesAndIsIdempotent(t *testing.T) {
	path := pgtest.URL(t)
	ctx := context.Background()
	s, err := Open(ctx, path)
	if err != nil {
		t.Fatal(err)
	}
	if err := s.SetKV(ctx, db.SetKVParams{Key: "a", Value: []byte("1"), UpdatedAt: 1}); err != nil {
		t.Fatal(err)
	}
	_ = s.Close()
	s2, err := Open(ctx, path) // reopen: migrations must not rerun or wipe data
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = s2.Close() }()
	v, err := s2.GetKV(ctx, "a")
	if err != nil || string(v) != "1" {
		t.Fatalf("data lost on reopen: %v %q", err, v)
	}
	if err := s2.Ping(ctx); err != nil {
		t.Fatal(err)
	}
}

func TestForeignKeysAreEnforced(t *testing.T) {
	s := open(t)
	if _, err := s.DB.Exec(`INSERT INTO remembered_sessions (session_id, expires_at) VALUES ('none', 1)`); err == nil {
		t.Fatal("foreign keys must be on")
	}
}

func TestOpenRefusesABadURLWithoutQuotingIt(t *testing.T) {
	_, err := Open(context.Background(), "postgresql://u:rahasia@host:notaport/db")
	if err == nil || strings.Contains(err.Error(), "rahasia") {
		t.Fatalf("err = %v", err)
	}
	if _, err := Open(context.Background(), pgtest.URL(t)+"_missing"); err == nil || !strings.Contains(err.Error(), "search_path") {
		t.Fatalf("a missing schema must be refused: %v", err)
	}
}

func TestTwoGatewaysStartTogether(t *testing.T) {
	url := pgtest.URL(t)
	errs := make(chan error, 4)
	for range cap(errs) {
		go func() {
			s, err := Open(context.Background(), url)
			if err == nil {
				err = s.Close()
			}
			errs <- err
		}()
	}
	for range cap(errs) {
		if err := <-errs; err != nil {
			t.Fatal(err)
		}
	}
}

func TestTxRollsBackOnError(t *testing.T) {
	s := open(t)
	ctx := context.Background()
	err := s.Tx(ctx, func(q *db.Queries) error {
		if err := q.SetKV(ctx, db.SetKVParams{Key: "x", Value: []byte("1"), UpdatedAt: 1}); err != nil {
			return err
		}
		return context.Canceled
	})
	if err == nil {
		t.Fatal("expected error")
	}
	if _, err := s.GetKV(ctx, "x"); err == nil {
		t.Fatal("write must be rolled back")
	}
	if err := s.Tx(ctx, func(q *db.Queries) error {
		return q.SetKV(ctx, db.SetKVParams{Key: "y", Value: []byte("2"), UpdatedAt: 1})
	}); err != nil {
		t.Fatal(err)
	}
	if v, err := s.GetKV(ctx, "y"); err != nil || string(v) != "2" {
		t.Fatal("commit must persist")
	}
}

func TestAuditPaging(t *testing.T) {
	s := open(t)
	ctx := context.Background()
	base := time.Now().Unix()
	for i := 0; i < 5; i++ {
		err := s.InsertAudit(ctx, db.InsertAuditParams{ID: string(rune('a' + i)), At: base + int64(i), Action: "unlock", Outcome: "success", Detail: "{}"})
		if err != nil {
			t.Fatal(err)
		}
	}
	page, err := s.ListAudit(ctx, db.ListAuditParams{Action: "", PageLimit: 2})
	if err != nil || len(page) != 2 || page[0].ID != "e" || page[1].ID != "d" {
		t.Fatalf("first page: %v %+v", err, page)
	}
	next, _ := s.ListAudit(ctx, db.ListAuditParams{CursorAt: page[1].At, CursorID: page[1].ID, Action: "", PageLimit: 10})
	if len(next) != 3 || next[0].ID != "c" {
		t.Fatalf("second page: %+v", next)
	}
	filtered, _ := s.ListAudit(ctx, db.ListAuditParams{Action: "nope", PageLimit: 10})
	if len(filtered) != 0 {
		t.Fatal("action filter")
	}
}
