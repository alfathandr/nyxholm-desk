// Package engines keeps one trading engine per user.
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
	State    string `json:"state"`
	RSSBytes int64  `json:"rssBytes"`
	Restarts int    `json:"restarts"`
}

// Report is the body of a supervisor call.
type Report struct {
	Engines        map[string]Status `json:"engines"`
	AvailableBytes int64             `json:"availableBytes"`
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

// Registry knows every engine.
type Registry struct {
	db              *sql.DB
	secret          []byte
	host            string // host name of the engine container
	provisionURL    string // PostgreSQL URL of the user that may create schemas
	supervisorToken string
	log             *slog.Logger
	now             func() time.Time

	OnRemoved func(userID string) // optional cleanup hook called after a deleted user's engine is deprovisioned

	mu          sync.Mutex
	provisioned map[string]bool
	ports       map[string]int
	report      Report
	reportedAt  time.Time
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
		supervisorToken: cfg.SupervisorToken, log: log, now: time.Now, provisioned: map[string]bool{}, ports: map[string]int{},
	}, nil
}

func (r *Registry) derive(purpose, userID string) string {
	return hex.EncodeToString(mac(r.secret, purpose+":"+userID))
}

// Token is the credential shared by the gateway and the engine of one user, in both directions.
func (r *Registry) Token(userID string) string { return userID + "." + r.derive("token", userID) }

// Identify returns the user whose engine holds token.
func (r *Registry) Identify(token string) (string, bool) {
	userID, _, ok := strings.Cut(token, ".")
	if !ok || userID == "" || subtle.ConstantTimeCompare([]byte(token), []byte(r.Token(userID))) != 1 {
		return "", false
	}
	return userID, true
}

// SchemaName is the schema and database user of one engine.
func SchemaName(userID string) string { return "engine_" + strings.ReplaceAll(userID, "-", "") }

// wanted selects the engines that should run. A disabled user keeps the engine, because it guards open positions.
const wanted = `SELECT u.id, u.role FROM users u WHERE (u.role = 'admin' AND u.disabled_at IS NULL)
 OR EXISTS (SELECT 1 FROM exness_accounts a WHERE a.user_id = u.id)`

// Has reports whether a user has an engine: every active admin, and every user with a stored Exness account.
func (r *Registry) Has(ctx context.Context, userID string) (bool, error) {
	var ok bool
	err := r.db.QueryRowContext(ctx, `SELECT EXISTS (SELECT 1 FROM (`+wanted+`) w WHERE w.id = $1)`, userID).Scan(&ok)
	return ok, err
}

// HasAccount reports whether a non-admin user has at least one stored Exness account.
func (r *Registry) HasAccount(ctx context.Context, userID string) (bool, error) {
	var ok bool
	err := r.db.QueryRowContext(ctx, `SELECT EXISTS (SELECT 1 FROM exness_accounts WHERE user_id = $1)`, userID).Scan(&ok)
	return ok, err
}

// Owners lists the users with an engine.
func (r *Registry) Owners(ctx context.Context) ([]string, error) {
	rows, err := r.db.QueryContext(ctx, wanted+` ORDER BY u.id`)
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

// Target points at the engine of the owner in ctx.
func (r *Registry) Target(ctx context.Context) (tradingx.Target, error) {
	id := owner.From(ctx)
	if id == "" {
		return tradingx.Target{}, ErrNone
	}
	r.mu.Lock()
	port, cached := r.ports[id]
	r.mu.Unlock()
	if !cached {
		err := r.db.QueryRowContext(ctx, `SELECT port FROM engines WHERE user_id = $1`, id).Scan(&port)
		if errors.Is(err, sql.ErrNoRows) {
			return tradingx.Target{}, ErrNone
		}
		if err != nil {
			return tradingx.Target{}, err
		}
		r.mu.Lock()
		r.ports[id] = port
		r.mu.Unlock()
	}
	if s, _ := r.Status(id); s.State == StateNoMemory {
		return tradingx.Target{}, ErrNoMemory
	}
	return tradingx.Target{
		URL:   &url.URL{Scheme: "http", Host: net.JoinHostPort(r.host, strconv.Itoa(port))},
		Token: r.Token(id),
	}, nil
}

// Status returns the last known state of one engine and the free memory of the server.
func (r *Registry) Status(userID string) (Status, int64) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.now().Sub(r.reportedAt) > staleAfter {
		return Status{State: StateUnknown}, 0
	}
	s, ok := r.report.Engines[userID]
	if !ok {
		s.State = StateStarting
	}
	return s, r.report.AvailableBytes
}

// WaitReady waits until the engine of the owner in ctx answers. A new engine needs a few seconds.
func (r *Registry) WaitReady(ctx context.Context, health func(context.Context) error, limit time.Duration) error {
	ctx, cancel := context.WithTimeout(ctx, limit)
	defer cancel()
	for {
		if health(ctx) == nil {
			return nil
		}
		if s, _ := r.Status(owner.From(ctx)); s.State == StateNoMemory {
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
		r.log.Error("history of a deleted user not dropped yet", "err", err) // the next call tries again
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
	ports, err := r.assignPorts(ctx)
	if err != nil {
		return nil, err
	}
	rows, err := r.db.QueryContext(ctx, wanted+` ORDER BY u.role, u.created_at, u.id`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	specs := []Spec{}
	for rows.Next() {
		var id, role string
		if err := rows.Scan(&id, &role); err != nil {
			return nil, err
		}
		if ports[id] == 0 {
			continue // added after the ports were assigned; the next call has it
		}
		specs = append(specs, Spec{ID: id, Port: ports[id], Token: r.Token(id), AI: role == "admin"})
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	for i := range specs {
		if specs[i].DatabaseURL, err = r.schema(ctx, specs[i].ID); err != nil {
			return nil, err
		}
	}
	return specs, nil
}

// dropRemoved deletes the history of deleted users once the supervisor reports that their engine is gone. It returns
// their ids, and the supervisor deletes the files of those engines.
func (r *Registry) dropRemoved(ctx context.Context, rep Report) ([]string, error) {
	rows, err := r.db.QueryContext(ctx, `SELECT user_id FROM removed_engines`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	gone, dropped := []string{}, []string{}
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			return nil, err
		}
		if _, running := rep.Engines[id]; !running {
			gone = append(gone, id)
		}
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	for _, id := range gone {
		if err := deprovision(ctx, r.provisionURL, SchemaName(id)); err != nil {
			return dropped, err
		}
		if _, err := r.db.ExecContext(ctx, `DELETE FROM removed_engines WHERE user_id = $1`, id); err != nil {
			return dropped, err
		}
		r.mu.Lock()
		delete(r.provisioned, id)
		delete(r.ports, id)
		r.mu.Unlock()
		if r.OnRemoved != nil {
			r.OnRemoved(id)
		}
		dropped = append(dropped, id)
	}
	return dropped, nil
}

const portHighWaterKey = "engine_port_highwater"

// assignPorts gives every engine a fixed port. A port is never reused, so an old address cannot reach a new user.
func (r *Registry) assignPorts(ctx context.Context) (map[string]int, error) {
	var missing bool
	if err := r.db.QueryRowContext(ctx, `SELECT EXISTS (SELECT 1 FROM (`+wanted+`) w WHERE w.id NOT IN (SELECT user_id FROM engines))`).Scan(&missing); err != nil {
		return nil, err
	}
	if missing {
		tx, err := store.BeginWrite(ctx, r.db)
		if err != nil {
			return nil, err
		}
		defer func() { _ = tx.Rollback() }()
		highWater := firstPort - 1
		var rawKV []byte
		if err := tx.QueryRowContext(ctx, `SELECT value FROM kv WHERE key = $1`, portHighWaterKey).Scan(&rawKV); err == nil {
			if n, perr := strconv.Atoi(strings.TrimSpace(string(rawKV))); perr == nil && n > highWater {
				highWater = n
			}
		} else if !errors.Is(err, sql.ErrNoRows) {
			return nil, err
		}
		var maxExisting int
		if err := tx.QueryRowContext(ctx, `SELECT COALESCE(MAX(port), $1) FROM (SELECT port FROM engines UNION ALL SELECT port FROM removed_engines) p`, highWater).Scan(&maxExisting); err != nil {
			return nil, err
		}
		if maxExisting > highWater {
			highWater = maxExisting
		}
		now := r.now().Unix()
		if _, err := tx.ExecContext(ctx, `INSERT INTO engines (user_id, port, created_at)
 SELECT w.id, $1 + ROW_NUMBER() OVER (ORDER BY w.role, w.id), $2
 FROM (`+wanted+`) w WHERE w.id NOT IN (SELECT user_id FROM engines)`, highWater, now); err != nil {
			return nil, err
		}
		var newMax int
		if err := tx.QueryRowContext(ctx, `SELECT COALESCE(MAX(port), $1) FROM (SELECT port FROM engines UNION ALL SELECT port FROM removed_engines) p`, highWater).Scan(&newMax); err != nil {
			return nil, err
		}
		if _, err := tx.ExecContext(ctx, `INSERT INTO kv (key, value, updated_at) VALUES ($1, $2, $3)
 ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at`,
			portHighWaterKey, []byte(strconv.Itoa(newMax)), now); err != nil {
			return nil, err
		}
		if err := tx.Commit(); err != nil {
			return nil, err
		}
	}
	rows, err := r.db.QueryContext(ctx, `SELECT user_id, port FROM engines`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	ports := map[string]int{}
	for rows.Next() {
		var id string
		var port int
		if err := rows.Scan(&id, &port); err != nil {
			return nil, err
		}
		ports[id] = port
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	r.mu.Lock()
	r.ports = make(map[string]int, len(ports))
	for id, port := range ports {
		r.ports[id] = port
	}
	r.mu.Unlock()
	return ports, nil
}

// schema makes sure the engine's schema exists (once per gateway run) and returns its URL.
func (r *Registry) schema(ctx context.Context, userID string) (string, error) {
	name, password := SchemaName(userID), r.derive("database", userID)
	r.mu.Lock()
	done := r.provisioned[userID]
	r.mu.Unlock()
	if !done {
		if err := provision(ctx, r.provisionURL, name, password); err != nil {
			return "", err
		}
		r.mu.Lock()
		r.provisioned[userID] = true
		r.mu.Unlock()
	}
	return engineURL(r.provisionURL, name, password)
}
