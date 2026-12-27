package server

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

func TestDeletingAUser(t *testing.T) {
	var positions atomic.Int32
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			t.Errorf("an admin must not write to the engine of a user: %s %s", r.Method, r.URL.Path)
		}
		if positions.Load() < 0 {
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"openPositionsCount":` + string(rune('0'+positions.Load())) + `}`))
	}))
	t.Cleanup(engine.Close)
	h := newTradingHarness(t, engine.URL)
	admin := h.onboard()
	h.svc.HasEngine = func(_ context.Context, u *db.User) (bool, error) { return u.Email != "tanpa@example.com", nil }
	del := func(id, query, access string) resp {
		return h.do("DELETE", "/v1/users/"+id+query, nil, bearer(access))
	}

	friend, access := h.friend("teman@example.com", "mm_hunter")
	id := h.userID("teman@example.com")
	if r := del(id, "", access); r.status != 403 {
		t.Fatalf("a user must not delete anybody: %d", r.status)
	}
	if r := del(h.userID(email), "?openPositions=keep", admin); code(r) != "admin_managed_on_server" {
		t.Fatalf("an admin account: %d %s", r.status, r.body)
	}
	if r := del("tidak-ada", "", admin); r.status != 404 {
		t.Fatalf("unknown: %d", r.status)
	}

	if _, err := h.st.DB.Exec(`INSERT INTO exness_accounts (id, alias, account_id, sealed_api_key, sealed_api_secret, created_at, updated_at, user_id)
 VALUES ('a', 'x', '1001', '', '', 0, 0, $1); `, id); err != nil {
		t.Fatal(err)
	}
	if _, err := h.st.DB.Exec(`INSERT INTO engines (user_id, port, created_at) VALUES ($1, 8101, 0)`, id); err != nil {
		t.Fatal(err)
	}
	for n, text := range map[int32]string{3: "3 posisi terbuka", -1: "tidak bisa diperiksa"} {
		positions.Store(n)
		if r := del(id, "", admin); code(r) != "user_has_positions" || !strings.Contains(string(r.body), text) {
			t.Fatalf("%d positions: %d %s", n, r.status, r.body)
		}
	}
	if r := friend.do("GET", "/v1/auth/sessions", nil, bearer(access)); r.status != 200 {
		t.Fatalf("a refused deletion changes nothing: %d", r.status)
	}
	if r := del(id, "?openPositions=keep", admin); r.status != 204 {
		t.Fatalf("confirmed: %d %s", r.status, r.body)
	}
	if r := friend.do("GET", "/v1/auth/sessions", nil, bearer(access)); r.status != 401 {
		t.Fatalf("the session must be over: %d", r.status)
	}
	var left, retired int
	if err := h.st.DB.QueryRow(`SELECT (SELECT COUNT(*) FROM exness_accounts) + (SELECT COUNT(*) FROM engines) + (SELECT COUNT(*) FROM bot_access),
 (SELECT COUNT(*) FROM removed_engines WHERE user_id = $1)`, id).Scan(&left, &retired); err != nil || left != 0 || retired != 1 {
		t.Fatalf("left behind: %d, retired %d, %v", left, retired, err)
	}
	if r := del(id, "", admin); r.status != 404 {
		t.Fatalf("twice: %d", r.status)
	}

	positions.Store(3)
	h.friend("tanpa@example.com")
	if r := del(h.userID("tanpa@example.com"), "", admin); r.status != 204 {
		t.Fatalf("without an engine: %d %s", r.status, r.body)
	}
	if _, access := h.friend("teman@example.com"); access == "" {
		t.Fatal("the email is free again")
	}
}
