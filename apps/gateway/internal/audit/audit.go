// Package audit records security-relevant events. Entries are appended to the database.
// Secrets never enter an entry.
package audit

import (
	"context"
	"encoding/json"
	"log/slog"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/logx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

// Outcomes.
const (
	Success = "success"
	Failure = "failure"
	Denied  = "denied"
)

// Actions recorded by auth. These are event names, not credentials.
const (
	ActionLogin               = "auth.login"
	ActionLogout              = "auth.logout"
	ActionSessionRevoked      = "auth.session.revoked"
	ActionReuseDetected       = "auth.refresh.reuse_detected"
	ActionLockout             = "auth.lockout"
	ActionPasswordChanged     = "auth.password.changed" // #nosec G101 -- an event name, not a credential
	ActionPhoneChanged        = "auth.phone.changed"
	ActionPasswordCode        = "auth.password.code" // #nosec G101 -- an event name, not a credential
	ActionUserCreated         = "users.created"
	ActionUserUpdated         = "users.updated"
	ActionUserDeleted         = "users.deleted"
	ActionUserBotConfigSynced = "users.bot_config_synced"
	ActionUserPassword        = "users.password.reset" // #nosec G101 -- an event name, not a credential
)

// Entry is one audit event.
type Entry struct {
	Action  string
	Outcome string
	Actor   string
	IP      string
	Detail  map[string]string
}

// Recorder appends entries.
type Recorder struct {
	st  *store.Store
	log *slog.Logger
	now func() time.Time
}

// New returns a Recorder.
func New(st *store.Store, log *slog.Logger) *Recorder {
	return &Recorder{st: st, log: log, now: time.Now}
}

// Record stores e. It never returns an error: auditing must not break the request, but failures are logged.
func (r *Recorder) Record(ctx context.Context, e Entry) {
	detail := map[string]string{}
	for k, v := range e.Detail {
		if logx.SafeKey(k) { // drop keys that look like secrets
			detail[k] = logx.Redact(v)
		}
	}
	raw, _ := json.Marshal(detail)
	err := r.st.InsertAudit(ctx, db.InsertAuditParams{
		ID: uuid.Must(uuid.NewV7()).String(), At: r.now().Unix(), Action: e.Action, Outcome: e.Outcome,
		Actor: e.Actor, Ip: e.IP, Detail: string(raw),
	})
	if err != nil {
		r.log.Error("audit write failed", "action", e.Action, "err", err)
	}
}
