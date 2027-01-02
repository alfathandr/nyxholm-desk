// Package engines keeps one trading engine per enabled Exness account (plus a fallback engine for active admins
// without any enabled Exness account so chart and guest views keep working).
//
// The engine container runs a supervisor that asks Sync every few seconds which engines should run and reports how
// they are doing. The gateway never needs access to Docker, and the supervisor keeps running engines alive while the
// gateway restarts.
package engines

import (
	"context"
	"crypto/subtle"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

var (
	// ErrNone: this user has no engine.
	ErrNone = errors.New("engines: no engine for this user")
	// ErrNoMemory: the server has no memory left for another engine.
	ErrNoMemory = errors.New("engines: not enough memory to start the engine")
	// ErrNotReady: the engine did not answer in time.
	ErrNotReady = errors.New("engines: the engine is not ready")
)

const (
	firstPort = 8101
	// staleAfter is how long the last report of the supervisor counts.
	staleAfter = 15 * time.Second
	// StateNoMemory is the state the supervisor reports for an engine it did not start.
	StateNoMemory = "no_memory"
	StateStarting = "starting"
	StateRunning  = "running"
	StateUnknown  = "unknown"
)

// Status is what the supervisor last said about one engine.
type Status struct {
	State         string `json:"state"`
	RSSBytes      int64  `json:"rssBytes"`
	Restarts      int    `json:"restarts"`
	UptimeSeconds int64  `json:"uptimeSeconds"`
	// Feed is nil until the engine has answered.
	Feed *Feed `json:"feed"`
}

// Feed describes the price stream of one engine.
type Feed struct {
	Status          string `json:"status"`
	Reconnects      int    `json:"reconnects"`
	PriceAgeSeconds *int64 `json:"priceAgeSeconds"`
}

// Report is the body of a supervisor call.
type Report struct {
	Engines        map[string]Status `json:"engines"`
	AvailableBytes int64             `json:"availableBytes"`
	MaxEngineBytes int64             `json:"maxEngineBytes"`
}

// Running is one engine that should run, whom it belongs to, and what the supervisor last said about it.
type Running struct {
	UserName     string `json:"userName"`
	AccountAlias string `json:"accountAlias"` // empty: an admin without an account
	Status
}

// Spec tells the supervisor how to run one engine.
type Spec struct {
	ID          string `json:"id"`
	Port        int    `json:"port"`
	Token       string `json:"token"`
	DatabaseURL string `json:"databaseUrl"`
	// AI is true for admins only. Other engines start without any AI address or key.
	AI bool `json:"ai"`
}

type targetEntry struct {
	engineID string
	port     int
	token    string
}

// Registry knows every engine.
type Registry struct {
	db              *sql.DB
	secret          []byte
	host            string // host name of the engine container
	provisionURL    string // PostgreSQL URL of the user that may create schemas
	supervisorToken string
	log             *slog.Logger
	now             func() time.Time

	OnRemoved func(engineID string) // optional cleanup hook called after a deleted engine is deprovisioned

	mu           sync.Mutex
	provisioned  map[string]bool
	ports        map[string]int    // userID -> fallback or active account port
	userActive   map[string]string // userID -> active/primary engineID for Status lookup
	accountPorts map[string]int    // accountID -> port
	report       Report
	reportedAt   time.Time
}

// Config is what New needs besides the database.
type Config struct {
	KEK             []byte
	Host            string
	ProvisionURL    string
	SupervisorToken string
}

// New returns a Registry.
func New(db *sql.DB, cfg Config, log *slog.Logger) (*Registry, error) {
	if len(cfg.KEK) != 32 || cfg.Host == "" || cfg.ProvisionURL == "" || len(cfg.SupervisorToken) < 32 {
		return nil, errors.New("engines: host, provisioning URL and a supervisor token of 32 characters or more are required")
	}
	return &Registry{
		db: db, secret: mac(cfg.KEK, "nyxholm engines v1"), host: cfg.Host, provisionURL: cfg.ProvisionURL,
		supervisorToken: cfg.SupervisorToken, log: log, now: time.Now,
		provisioned: map[string]bool{}, ports: map[string]int{}, userActive: map[string]string{}, accountPorts: map[string]int{},
	}, nil
}

func (r *Registry) derive(purpose, id string) string {
	return hex.EncodeToString(mac(r.secret, purpose+":"+id))
}

// Token is the credential shared by the gateway and a user-level fallback engine, in both directions.
func (r *Registry) Token(userID string) string { return userID + "." + r.derive("token", userID) }

// AccountToken is the credential shared by the gateway and a specific Exness account engine.
func (r *Registry) AccountToken(userID, accountID string) string {
	return userID + ":" + accountID + "." + r.derive("token", userID+":"+accountID)
}

// IdentifyEngine returns the user ID and optional Exness account ID for an engine token.
func (r *Registry) IdentifyEngine(token string) (userID, accountID string, ok bool) {
	prefix, _, hasDot := strings.Cut(token, ".")
	if !hasDot || prefix == "" {
		return "", "", false
	}
	if u, a, hasColon := strings.Cut(prefix, ":"); hasColon {
		if u == "" || a == "" || subtle.ConstantTimeCompare([]byte(token), []byte(r.AccountToken(u, a))) != 1 {
			return "", "", false
		}
		return u, a, true
	}
	if subtle.ConstantTimeCompare([]byte(token), []byte(r.Token(prefix))) != 1 {
		return "", "", false
	}
	return prefix, "", true
}

// Identify returns the user whose engine holds token.
func (r *Registry) Identify(token string) (string, bool) {
	u, _, ok := r.IdentifyEngine(token)
	return u, ok
}

// SchemaName is the schema and database user of one engine.
func SchemaName(id string) string {
	clean := strings.ReplaceAll(strings.ReplaceAll(id, "-", ""), "_", "")
	return "engine_" + clean
}

// wantedOwners selects users who have an engine (active admins, or anyone with a stored Exness account).
const wantedOwners = `SELECT u.id, u.role FROM users u WHERE (u.role = 'admin' AND u.disabled_at IS NULL)
 OR EXISTS (SELECT 1 FROM exness_accounts a WHERE a.user_id = u.id)`

// wantedFallbackAdmins selects active admins without any enabled Exness account (for guest/chart views).
const wantedFallbackAdmins = `SELECT u.id, u.role, u.created_at FROM users u
 WHERE u.role = 'admin' AND u.disabled_at IS NULL
 AND NOT EXISTS (SELECT 1 FROM exness_accounts a WHERE a.user_id = u.id AND a.enabled = 1)`

// wantedAccounts selects every enabled Exness account across all users.
const wantedAccounts = `SELECT a.id, a.user_id, u.role FROM exness_accounts a
 JOIN users u ON u.id = a.user_id
 WHERE a.enabled = 1`

// Has reports whether a user has an engine: every active admin, and every user with a stored Exness account.
func (r *Registry) Has(ctx context.Context, userID string) (bool, error) {
	var ok bool
	err := r.db.QueryRowContext(ctx, `SELECT EXISTS (SELECT 1 FROM (`+wantedOwners+`) w WHERE w.id = $1)`, userID).Scan(&ok)
	return ok, err
}

// HasAccount reports whether a non-admin user has at least one stored Exness account.
func (r *Registry) HasAccount(ctx context.Context, userID string) (bool, error) {
	var ok bool
	err := r.db.QueryRowContext(ctx, `SELECT EXISTS (SELECT 1 FROM exness_accounts WHERE user_id = $1)`, userID).Scan(&ok)
	return ok, err
}

// Owners lists the users with an engine or stored Exness account.
func (r *Registry) Owners(ctx context.Context) ([]string, error) {
	rows, err := r.db.QueryContext(ctx, wantedOwners+` ORDER BY u.id`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	var out []string
	for rows.Next() {
		var id, role string
		if err := rows.Scan(&id, &role); err != nil {
			return nil, err
		}
		out = append(out, id)
	}
	return out, rows.Err()
}

// AccountIDs lists all enabled Exness account IDs belonging to userID that have an account engine row.
func (r *Registry) AccountIDs(ctx context.Context, userID string) ([]string, error) {
	rows, err := r.db.QueryContext(ctx,
		`SELECT ae.account_id FROM account_engines ae
		 JOIN exness_accounts a ON a.id = ae.account_id
		 WHERE ae.user_id = $1 AND a.enabled = 1
		 ORDER BY a.is_active DESC, ae.created_at ASC, ae.account_id ASC`, userID)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	var out []string
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			return nil, err
		}
		out = append(out, id)
	}
	return out, rows.Err()
}

// ScheduleAccountRemoval moves a single Exness account's engine into removed_engines inside tx so its schema and
// data directory are cleaned up after the supervisor stops it.
func (r *Registry) ScheduleAccountRemoval(ctx context.Context, tx *sql.Tx, accountID string) error {
	_, err := tx.ExecContext(ctx,
		`INSERT INTO removed_engines (user_id, port, schema_name)
		 SELECT account_id, port, schema_name FROM account_engines WHERE account_id = $1
		 ON CONFLICT (user_id) DO NOTHING`, accountID)
	if err != nil {
		return err
	}
	_, err = tx.ExecContext(ctx, `DELETE FROM account_engines WHERE account_id = $1`, accountID)
	return err
}

func (r *Registry) resolveTarget(ctx context.Context, userID, accountID string) (targetEntry, error) {
	if accountID != "" {
		var port int
		err := r.db.QueryRowContext(ctx,
			`SELECT port FROM account_engines WHERE account_id = $1 AND user_id = $2`, accountID, userID).Scan(&port)
		if errors.Is(err, sql.ErrNoRows) {
			return targetEntry{}, ErrNone
		}
		if err != nil {
			return targetEntry{}, err
		}
		return targetEntry{engineID: accountID, port: port, token: r.AccountToken(userID, accountID)}, nil
	}
	var acctID string
	var port int
	err := r.db.QueryRowContext(ctx,
		`SELECT ae.account_id, ae.port FROM account_engines ae
		 JOIN exness_accounts a ON a.id = ae.account_id
		 WHERE ae.user_id = $1 AND a.enabled = 1
		 ORDER BY a.is_active DESC, ae.created_at ASC, ae.account_id ASC LIMIT 1`, userID).Scan(&acctID, &port)
	if err == nil {
		return targetEntry{engineID: acctID, port: port, token: r.AccountToken(userID, acctID)}, nil
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return targetEntry{}, err
	}
	err = r.db.QueryRowContext(ctx, `SELECT port FROM engines WHERE user_id = $1`, userID).Scan(&port)
	if errors.Is(err, sql.ErrNoRows) {
		return targetEntry{}, ErrNone
	}
	if err != nil {
		return targetEntry{}, err
	}
	return targetEntry{engineID: userID, port: port, token: r.Token(userID)}, nil
}

// Target points at the engine of the owner (and optional Exness account) in ctx.
func (r *Registry) Target(ctx context.Context) (tradingx.Target, error) {
	userID := owner.From(ctx)
	if userID == "" {
		return tradingx.Target{}, ErrNone
	}
	accountID := owner.AccountFrom(ctx)
	entry, err := r.resolveTarget(ctx, userID, accountID)
	if err != nil {
		return tradingx.Target{}, err
	}
	r.mu.Lock()
	if accountID != "" {
		r.accountPorts[accountID] = entry.port
	} else {
		r.ports[userID] = entry.port
		r.userActive[userID] = entry.engineID
	}
	r.mu.Unlock()
	if s, _ := r.AccountStatus(entry.engineID); s.State == StateNoMemory {
		return tradingx.Target{}, ErrNoMemory
	}
	return tradingx.Target{
		URL:   &url.URL{Scheme: "http", Host: net.JoinHostPort(r.host, strconv.Itoa(entry.port))},
		Token: entry.token,
	}, nil
}

// AccountStatus returns the last known state of one engine (account ID or fallback user ID) and free server memory.
func (r *Registry) AccountStatus(engineID string) (Status, int64) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.now().Sub(r.reportedAt) > staleAfter {
		return Status{State: StateUnknown}, 0
	}
	s, ok := r.report.Engines[engineID]
	if !ok {
		s.State = StateStarting
	}
	return s, r.report.AvailableBytes
}

// Status returns the last known state of a user's active/fallback engine and the free memory of the server.
func (r *Registry) Status(userID string) (Status, int64) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.now().Sub(r.reportedAt) > staleAfter {
		return Status{State: StateUnknown}, 0
	}
	if s, ok := r.report.Engines[userID]; ok {
		return s, r.report.AvailableBytes
	}
	if eid := r.userActive[userID]; eid != "" {
		if s, ok := r.report.Engines[eid]; ok {
			return s, r.report.AvailableBytes
		}
	}
	return Status{State: StateStarting}, r.report.AvailableBytes
}

// Overview returns every engine that should run and the last report. fresh is false when the supervisor has been
// silent, and then nothing is known about the engines.
func (r *Registry) Overview(ctx context.Context) (list []Running, rep Report, fresh bool, err error) {
	rows, err := r.db.QueryContext(ctx,
		`SELECT id, name, alias FROM (
		   SELECT a.id, COALESCE(NULLIF(u.name, ''), u.email) AS name, a.alias, u.role, u.created_at FROM exness_accounts a JOIN users u ON u.id = a.user_id WHERE a.enabled = 1
		   UNION ALL
		   SELECT f.id, COALESCE(NULLIF(u.name, ''), u.email), '', f.role, f.created_at FROM (`+wantedFallbackAdmins+`) f JOIN users u ON u.id = f.id
		 ) e ORDER BY role, created_at, alias, id`)
	if err != nil {
		return nil, Report{}, false, err
	}
	defer func() { _ = rows.Close() }()
	list = []Running{}
	for rows.Next() {
		var id string
		var e Running
		if err := rows.Scan(&id, &e.UserName, &e.AccountAlias); err != nil {
			return nil, Report{}, false, err
		}
		e.Status, _ = r.AccountStatus(id)
		list = append(list, e)
	}
	r.mu.Lock()
	rep, fresh = r.report, r.now().Sub(r.reportedAt) <= staleAfter
	r.mu.Unlock()
	return list, rep, fresh, rows.Err()
}

// WaitReady waits until the engine of the owner (and optional account) in ctx answers.
func (r *Registry) WaitReady(ctx context.Context, health func(context.Context) error, limit time.Duration) error {
	ctx, cancel := context.WithTimeout(ctx, limit)
	defer cancel()
	for {
		if health(ctx) == nil {
			return nil
		}
		var s Status
		if acctID := owner.AccountFrom(ctx); acctID != "" {
			s, _ = r.AccountStatus(acctID)
		} else {
			s, _ = r.Status(owner.From(ctx))
		}
		if s.State == StateNoMemory {
			return ErrNoMemory
		}
		select {
		case <-ctx.Done():
			return ErrNotReady
		case <-time.After(250 * time.Millisecond):
		}
	}
}

// ServeHTTP answers the supervisor: POST a Report, get the engines to run.
func (r *Registry) ServeHTTP(w http.ResponseWriter, req *http.Request) {
	token, _ := strings.CutPrefix(req.Header.Get("Authorization"), "Bearer ")
	if subtle.ConstantTimeCompare([]byte(token), []byte(r.supervisorToken)) != 1 {
		http.Error(w, "unauthorized", http.StatusUnauthorized)
		return
	}
	var rep Report
	if req.Method != http.MethodPost || json.NewDecoder(io.LimitReader(req.Body, 1<<20)).Decode(&rep) != nil {
		http.Error(w, "bad request", http.StatusBadRequest)
		return
	}
	removed, err := r.dropRemoved(req.Context(), rep)
	if err != nil {
		r.log.Error("history of a deleted engine not dropped yet", "err", err) // the next call tries again
	}
	specs, err := r.Sync(req.Context(), rep)
	if err != nil {
		r.log.Error("engine list failed", "err", err)
		http.Error(w, "engine list unavailable", http.StatusServiceUnavailable)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	_ = json.NewEncoder(w).Encode(map[string]any{"engines": specs, "removed": removed})
}

// Sync stores a report and returns the engines that should run. Any error means "keep what is running": the
// supervisor stops engines only when a complete list no longer names them.
func (r *Registry) Sync(ctx context.Context, rep Report) ([]Spec, error) {
	r.mu.Lock()
	r.report, r.reportedAt = rep, r.now()
	r.mu.Unlock()
	if err := r.assignPorts(ctx); err != nil {
		return nil, err
	}
	specs := []Spec{}
	userActive := map[string]string{}
	type schemaJob struct {
		idx        int
		engineID   string
		schemaName string
	}
	jobs := []schemaJob{}

	// 1. One engine per enabled Exness account.
	acctRows, err := r.db.QueryContext(ctx,
		`SELECT a.id, a.user_id, u.role, ae.port, ae.schema_name, a.is_active
		 FROM account_engines ae
		 JOIN exness_accounts a ON a.id = ae.account_id
		 JOIN users u ON u.id = a.user_id
		 WHERE a.enabled = 1
		 ORDER BY u.role, u.created_at, a.is_active DESC, ae.created_at, a.id`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = acctRows.Close() }()
	acctPorts := map[string]int{}
	for acctRows.Next() {
		var acctID, userID, role, schemaName string
		var port, isActive int
		if err := acctRows.Scan(&acctID, &userID, &role, &port, &schemaName, &isActive); err != nil {
			return nil, err
		}
		acctPorts[acctID] = port
		if isActive != 0 || userActive[userID] == "" {
			userActive[userID] = acctID
		}
		jobs = append(jobs, schemaJob{idx: len(specs), engineID: acctID, schemaName: schemaName})
		specs = append(specs, Spec{
			ID:    acctID,
			Port:  port,
			Token: r.AccountToken(userID, acctID),
			AI:    role == "admin",
		})
	}
	if err := acctRows.Err(); err != nil {
		return nil, err
	}

	// 2. Fallback engine for active admins with no enabled Exness account.
	adminRows, err := r.db.QueryContext(ctx,
		`SELECT u.id, u.role, e.port
		 FROM (`+wantedFallbackAdmins+`) u
		 JOIN engines e ON e.user_id = u.id
		 ORDER BY u.created_at, u.id`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = adminRows.Close() }()
	fallbackPorts := map[string]int{}
	for adminRows.Next() {
		var userID, role string
		var port int
		if err := adminRows.Scan(&userID, &role, &port); err != nil {
			return nil, err
		}
		fallbackPorts[userID] = port
		if userActive[userID] == "" {
			userActive[userID] = userID
		}
		jobs = append(jobs, schemaJob{idx: len(specs), engineID: userID, schemaName: SchemaName(userID)})
		specs = append(specs, Spec{
			ID:    userID,
			Port:  port,
			Token: r.Token(userID),
			AI:    role == "admin",
		})
	}
	if err := adminRows.Err(); err != nil {
		return nil, err
	}

	for _, j := range jobs {
		dbURL, serr := r.schema(ctx, j.engineID, j.schemaName)
		if serr != nil {
			return nil, serr
		}
		specs[j.idx].DatabaseURL = dbURL
	}

	r.mu.Lock()
	r.accountPorts = acctPorts
	r.ports = fallbackPorts
	r.userActive = userActive
	r.mu.Unlock()
	return specs, nil
}

// dropRemoved deletes the history of deleted engines once the supervisor reports that they are gone.
func (r *Registry) dropRemoved(ctx context.Context, rep Report) ([]string, error) {
	rows, err := r.db.QueryContext(ctx, `SELECT user_id, schema_name FROM removed_engines`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	type goneItem struct {
		id         string
		schemaName string
	}
	gone, dropped := []goneItem{}, []string{}
	for rows.Next() {
		var g goneItem
		if err := rows.Scan(&g.id, &g.schemaName); err != nil {
			return nil, err
		}
		if _, running := rep.Engines[g.id]; !running {
			if g.schemaName == "" {
				g.schemaName = SchemaName(g.id)
			}
			gone = append(gone, g)
		}
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	for _, g := range gone {
		if err := deprovision(ctx, r.provisionURL, g.schemaName); err != nil {
			return dropped, err
		}
		if _, err := r.db.ExecContext(ctx, `DELETE FROM removed_engines WHERE user_id = $1`, g.id); err != nil {
			return dropped, err
		}
		r.mu.Lock()
		delete(r.provisioned, g.schemaName)
		delete(r.ports, g.id)
		delete(r.accountPorts, g.id)
		r.mu.Unlock()
		if r.OnRemoved != nil {
			r.OnRemoved(g.id)
		}
		dropped = append(dropped, g.id)
	}
	return dropped, nil
}

const portHighWaterKey = "engine_port_highwater"

// assignPorts gives every wanted account engine and fallback admin engine a unique, never-reused port.
func (r *Registry) assignPorts(ctx context.Context) error {
	var missingAcct, missingAdmin bool
	if err := r.db.QueryRowContext(ctx,
		`SELECT EXISTS (SELECT 1 FROM (`+wantedAccounts+`) w WHERE w.id NOT IN (SELECT account_id FROM account_engines))`).Scan(&missingAcct); err != nil {
		return err
	}
	if err := r.db.QueryRowContext(ctx,
		`SELECT EXISTS (SELECT 1 FROM (`+wantedFallbackAdmins+`) w WHERE w.id NOT IN (SELECT user_id FROM engines))`).Scan(&missingAdmin); err != nil {
		return err
	}
	if !missingAcct && !missingAdmin {
		return nil
	}
	tx, err := store.BeginWrite(ctx, r.db)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()

	highWater := firstPort - 1
	var rawKV []byte
	if err := tx.QueryRowContext(ctx, `SELECT value FROM kv WHERE key = $1`, portHighWaterKey).Scan(&rawKV); err == nil {
		if n, perr := strconv.Atoi(strings.TrimSpace(string(rawKV))); perr == nil && n > highWater {
			highWater = n
		}
	} else if !errors.Is(err, sql.ErrNoRows) {
		return err
	}
	maxPort := func() (int, error) {
		var m int
		qerr := tx.QueryRowContext(ctx,
			`SELECT COALESCE(MAX(port), $1) FROM (
				SELECT port FROM engines
				UNION ALL SELECT port FROM account_engines
				UNION ALL SELECT port FROM removed_engines
			) p`, highWater).Scan(&m)
		return m, qerr
	}
	if m, merr := maxPort(); merr != nil {
		return merr
	} else if m > highWater {
		highWater = m
	}

	now := r.now().Unix()
	if missingAcct {
		if _, err := tx.ExecContext(ctx,
			`INSERT INTO account_engines (account_id, user_id, port, schema_name, created_at)
			 SELECT w.id, w.user_id, $1 + ROW_NUMBER() OVER (ORDER BY w.role, w.user_id, w.id), 'engine_' || replace(w.id, '-', ''), $2
			 FROM (`+wantedAccounts+`) w
			 WHERE w.id NOT IN (SELECT account_id FROM account_engines)`, highWater, now); err != nil {
			return err
		}
		if m, merr := maxPort(); merr != nil {
			return merr
		} else if m > highWater {
			highWater = m
		}
	}
	if missingAdmin {
		if _, err := tx.ExecContext(ctx,
			`INSERT INTO engines (user_id, port, created_at)
			 SELECT w.id, $1 + ROW_NUMBER() OVER (ORDER BY w.role, w.id), $2
			 FROM (`+wantedFallbackAdmins+`) w
			 WHERE w.id NOT IN (SELECT user_id FROM engines)`, highWater, now); err != nil {
			return err
		}
		if m, merr := maxPort(); merr != nil {
			return merr
		} else if m > highWater {
			highWater = m
		}
	}
	if _, err := tx.ExecContext(ctx, `INSERT INTO kv (key, value, updated_at) VALUES ($1, $2, $3)
		ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at`,
		portHighWaterKey, []byte(strconv.Itoa(highWater)), now); err != nil {
		return err
	}
	return tx.Commit()
}

// schema makes sure the engine's schema exists (once per gateway run) and returns its URL.
func (r *Registry) schema(ctx context.Context, engineID, schemaName string) (string, error) {
	if schemaName == "" {
		schemaName = SchemaName(engineID)
	}
	password := r.derive("database", schemaName)
	r.mu.Lock()
	done := r.provisioned[schemaName]
	r.mu.Unlock()
	if !done {
		if err := provision(ctx, r.provisionURL, schemaName, password); err != nil {
			return "", err
		}
		r.mu.Lock()
		r.provisioned[schemaName] = true
		r.mu.Unlock()
	}
	return engineURL(r.provisionURL, schemaName, password)
}
