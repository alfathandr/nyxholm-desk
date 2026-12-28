package server

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

// DeleteUserHandler serves DELETE /v1/users/{id}. Positions stay open at Exness, because an admin cannot trade on
// the account of a user, so while there are any the admin has to repeat the request with ?openPositions=keep.
func (f *Features) DeleteUserHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx, id := httpctx.With(r.Context(), r, w), r.PathValue("id")
		left, err := f.leftOpen(ctx, id)
		if err != nil {
			problem.Respond(f.Log)(w, r, err)
			return
		}
		if left != "" && r.URL.Query().Get("openPositions") != "keep" {
			problem.Write(w, r, http.StatusConflict, "user_has_positions", left)
			return
		}
		user, err := f.Auth.Users.Delete(ctx, id)
		switch {
		case errors.Is(err, auth.ErrNoUser):
			problem.NotFound(w, r)
			return
		case errors.Is(err, auth.ErrAdminUser):
			problem.Write(w, r, http.StatusForbidden, "admin_managed_on_server", "Akun admin hanya diubah lewat perintah di server.")
			return
		case err != nil:
			problem.Respond(f.Log)(w, r, err)
			return
		}
		detail := map[string]string{"user": user.Email}
		if left != "" {
			detail["openPositions"] = "kept"
		}
		f.record(ctx, audit.ActionUserDeleted, audit.Success, detail)
		w.WriteHeader(http.StatusNoContent)
	})
}

// leftOpen says what would stay behind at Exness without an engine to watch it, or "" when nothing would.
func (f *Features) leftOpen(ctx context.Context, id string) (string, error) {
	u, err := f.St.GetUser(ctx, id)
	if err != nil || u.Role == "admin" || f.Trading == nil {
		return "", nil //nolint:nilerr // Delete answers for a user that is not there
	}
	if ok, err := f.Auth.HasEngine(ctx, &u); err != nil || !ok {
		return "", err
	}
	var targets []string
	if f.Engines != nil {
		if acctIDs, aerr := f.Engines.AccountIDs(ctx, id); aerr == nil && len(acctIDs) > 0 {
			targets = acctIDs
		}
	}
	if len(targets) == 0 {
		targets = []string{""}
	}
	total := 0
	unknown := false
	for _, acctID := range targets {
		baseCtx := owner.With(ctx, id)
		if acctID != "" {
			baseCtx = owner.WithAccount(baseCtx, acctID)
		}
		actx, cancel := context.WithTimeout(baseCtx, 5*time.Second)
		var acc struct {
			Positions *int `json:"openPositionsCount"`
		}
		_, ferr := f.Trading.ForwardJSON(actx, http.MethodGet, "/v1/trading/account", nil, "", &acc)
		cancel()
		if ferr != nil || acc.Positions == nil {
			unknown = true
			continue
		}
		total += *acc.Positions
	}
	if total > 0 {
		return fmt.Sprintf("Pengguna ini masih punya %d posisi terbuka di Exness.", total), nil
	}
	if unknown {
		return "Posisi pengguna ini tidak bisa diperiksa sekarang. Mungkin masih ada posisi terbuka di Exness.", nil
	}
	return "", nil
}
