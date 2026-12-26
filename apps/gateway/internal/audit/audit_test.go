package audit

import (
	"context"
	"log/slog"
	"strings"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/pgtest"
)

func TestRecordStoresEntryAndStripsSecrets(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(ctx, pgtest.URL(t))
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = st.Close() }()
	r := New(st, slog.New(slog.DiscardHandler))
	r.Record(ctx, Entry{Action: ActionLogin, Outcome: Success, Actor: "alfathandr@gmail.com", IP: "203.0.113.1",
		Detail: map[string]string{
			"device":        "MacBook",
			"refresh_token": "SHOULD-NOT-APPEAR",
			"note":          "bearer abcdefghijklmnop was used",
		}})
	rows, err := st.ListAudit(ctx, db.ListAuditParams{PageLimit: 10})
	if err != nil || len(rows) != 1 {
		t.Fatalf("rows=%d err=%v", len(rows), err)
	}
	d := rows[0].Detail
	if strings.Contains(d, "SHOULD-NOT-APPEAR") || strings.Contains(d, "abcdefghijklmnop") || strings.Contains(d, "refresh_token") {
		t.Fatalf("secret leaked into audit detail: %s", d)
	}
	if !strings.Contains(d, "MacBook") || rows[0].Action != ActionLogin || rows[0].Outcome != Success {
		t.Fatalf("entry: %+v", rows[0])
	}
}

func TestRecordSurvivesStoreFailure(t *testing.T) {
	ctx := context.Background()
	st, _ := store.Open(ctx, pgtest.URL(t))
	_ = st.Close()
	New(st, slog.New(slog.DiscardHandler)).Record(ctx, Entry{Action: ActionLogin, Outcome: Failure}) // must not panic
}
