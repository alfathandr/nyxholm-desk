// Package audit records security-relevant events (blueprint §10.2 A09). Entries are appended to
// SQLite and flushed to Drive appData + R2 by the flusher (Fase 0 step 10). Secrets never enter an entry.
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

// Actions recorded in Fase 0. These are event names, not credentials.
// #nosec G101 -- false positive: identifiers contain the word "passkey"
const (
	ActionPasskeyRegistered  = "auth.passkey.registered"
	ActionPasskeyDeleted     = "auth.passkey.deleted"
	ActionLogin              = "auth.login"
	ActionStepUp             = "auth.stepup"
	ActionLogout             = "auth.logout"
	ActionSessionRevoked     = "auth.session.revoked"
	ActionReuseDetected      = "auth.refresh.reuse_detected"
	ActionCloneWarning       = "auth.passkey.clone_warning"
	ActionLockout            = "auth.lockout"
	ActionVaultWrite         = "vault.write"
	ActionVaultBackup        = "vault.backup"
	ActionVaultRestore       = "vault.restore"
	ActionIntegrationLinked  = "integration.linked"
	ActionIntegrationDrop    = "integration.disconnected"
	ActionEscrowKey          = "integration.escrow_key"
	ActionIntegrationRestore = "integration.restored"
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
