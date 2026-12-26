package store

import (
	"context"
	"strconv"
	"sync"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

// A transaction that reads before it writes must see the result of every transaction before it.
func TestTxReadThenWriteLosesNothing(t *testing.T) {
	ctx := context.Background()
	s := open(t)
	if err := s.SetKV(ctx, db.SetKVParams{Key: "n", Value: []byte("0")}); err != nil {
		t.Fatal(err)
	}
	const workers, rounds = 6, 10
	var wg sync.WaitGroup
	for range workers {
		wg.Go(func() {
			for range rounds {
				err := s.Tx(ctx, func(q *db.Queries) error {
					v, err := q.GetKV(ctx, "n")
					if err != nil {
						return err
					}
					n, _ := strconv.Atoi(string(v))
					return q.SetKV(ctx, db.SetKVParams{Key: "n", Value: []byte(strconv.Itoa(n + 1))})
				})
				if err != nil {
					t.Error(err)
				}
			}
		})
	}
	wg.Wait()
	if v, _ := s.GetKV(ctx, "n"); string(v) != strconv.Itoa(workers*rounds) {
		t.Fatalf("n = %s, want %d", v, workers*rounds)
	}
}
