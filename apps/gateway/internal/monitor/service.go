package monitor

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx"
)

// Intervals (MON-02).
const (
	LightEvery = 30 * time.Second
	HeavyEvery = 5 * time.Minute
)

// ErrNotFound is returned for unknown hosts.
var ErrNotFound = errors.New("monitor: host not found")

// ErrNeedsKnownKey is returned when a registered hop has no trusted fingerprint: monitoring never does TOFU.
var ErrNeedsKnownKey = errors.New("monitor: every hop needs a trusted host key")

// StoredHop is the persisted (sealed) form of a hop.
type StoredHop struct {
	Address     string   `json:"address"`
	Port        int      `json:"port"`
	User        string   `json:"user"`
	Password    string   `json:"password,omitempty"`
	PrivateKey  string   `json:"privateKey,omitempty"`
	Passphrase  string   `json:"passphrase,omitempty"`
	Certificate string   `json:"certificate,omitempty"`
	Known       []string `json:"known"`
}

func toHops(in []StoredHop) []sshx.Hop {
	out := make([]sshx.Hop, len(in))
	for i, h := range in {
		out[i] = sshx.Hop{Address: h.Address, Port: h.Port, User: h.User, KnownFingerprints: h.Known,
			Auth: sshx.Auth{Password: h.Password, PrivateKey: h.PrivateKey, Passphrase: h.Passphrase, Certificate: h.Certificate}}
	}
	return out
}

// Config registers a host for monitoring.
type Config struct {
	HostID     string
	Label      string
	Address    string
	Hops       []StoredHop
	Thresholds Thresholds
	SSLDomains []string
}

// HostStatus is the summary shown on the monitoring page (MON-09).
type HostStatus struct {
	HostID      string     `json:"hostId"`
	Label       string     `json:"label"`
	Address     string     `json:"address"`
	Enabled     bool       `json:"enabled"`
	State       string     `json:"state"` // ok | warning | danger | unreachable | pending
	LastOK      int64      `json:"lastOk"`
	Failures    int        `json:"failures"`
	Sample      *Sample    `json:"sample,omitempty"`
	Hostname    string     `json:"hostname,omitempty"`
	OS          string     `json:"os,omitempty"`
	Kernel      string     `json:"kernel,omitempty"`
	CPUModel    string     `json:"cpuModel,omitempty"`
	Cores       int        `json:"cores,omitempty"`
	Disks       []Disk     `json:"disks,omitempty"`
	Procs       []Proc     `json:"procs,omitempty"`
	ProcsMem    []Proc     `json:"procsMem,omitempty"`
	Listen      []Listener `json:"listen,omitempty"`
	Security    *Security  `json:"security,omitempty"`
	Firing      []string   `json:"firing"`
	AlertSince  int64      `json:"alertSince,omitempty"`
	Thresholds  Thresholds `json:"thresholds"`
	SSLDomains  []string   `json:"sslDomains"`
	HeavyAt     int64      `json:"heavyAt"`
	ServiceDown int        `json:"servicesDown"`
	Containers  int        `json:"containers"`
}

type run struct {
	cfg      Config
	enabled  bool
	cancel   context.CancelFunc
	chain    *sshx.Chain
	prev     *Raw
	heavy    *Raw
	last     *Sample
	failures int
	lastOK   time.Time
	ticks    int
	acc      []Sample // 30 s samples awaiting rollup
	acc5     []Sample // 5 min samples awaiting hourly rollup
}

// Service owns collectors for all registered hosts.
type Service struct {
	DB       *sql.DB
	Env      *crypto.Envelope
	SSH      *sshx.Manager
	Log      *slog.Logger
	Notifier *Notifier
	Engine   *Engine
	SSL      func(ctx context.Context, domain string) (days int, err error) // injectable for tests
	Light    time.Duration                                                  // override for tests
	now      func() time.Time

	mu    sync.Mutex
	hosts map[string]*run
	root  context.Context
	wg    sync.WaitGroup
}

// New creates the service.
func New(db *sql.DB, env *crypto.Envelope, ssh *sshx.Manager, n *Notifier, log *slog.Logger) *Service {
	return &Service{DB: db, Env: env, SSH: ssh, Notifier: n, Log: log, Engine: NewEngine(nil), Light: LightEvery, now: time.Now, hosts: map[string]*run{}}
}

func (s *Service) seal(hops []StoredHop, id string) ([]byte, error) {
	b, _ := json.Marshal(hops) // #nosec G117 -- credentials are sealed with the server KEK before they touch disk
	return s.Env.Seal(b, []byte("mon:"+id))
}

// Register stores (replacing) a host's monitoring config and (re)starts its collector.
func (s *Service) Register(ctx context.Context, c Config) error {
	if c.HostID == "" || len(c.Hops) == 0 || len(c.Hops) > sshx.MaxHops {
		return errors.New("monitor: invalid config")
	}
	for _, h := range c.Hops {
		if len(h.Known) == 0 {
			return ErrNeedsKnownKey
		}
	}
	enc, err := s.seal(c.Hops, c.HostID)
	if err != nil {
		return err
	}
	th, _ := json.Marshal(c.Thresholds)
	dom, _ := json.Marshal(c.SSLDomains)
	now := s.now().Unix()
	if _, err := s.DB.ExecContext(ctx, `INSERT INTO mon_hosts(host_id,label,address,enc_hops,enabled,thresholds,ssl_domains,created_at,updated_at) VALUES(?,?,?,?,1,?,?,?,?)
		ON CONFLICT(host_id) DO UPDATE SET label=excluded.label, address=excluded.address, enc_hops=excluded.enc_hops, enabled=1, thresholds=excluded.thresholds, ssl_domains=excluded.ssl_domains, updated_at=excluded.updated_at`,
		c.HostID, c.Label, c.Address, enc, string(th), string(dom), now, now); err != nil {
		return err
	}
	s.start(c)
	return nil
}

// Unregister stops monitoring and removes stored credentials and history.
func (s *Service) Unregister(ctx context.Context, hostID string) error {
	s.stop(hostID)
	for _, q := range []string{`DELETE FROM mon_hosts WHERE host_id=?`, `DELETE FROM mon_samples WHERE host_id=?`, `DELETE FROM mon_heavy WHERE host_id=?`} {
		if _, err := s.DB.ExecContext(ctx, q, hostID); err != nil {
			return err
		}
	}
	return nil
}

func (s *Service) stop(id string) {
	s.mu.Lock()
	r := s.hosts[id]
	delete(s.hosts, id)
	s.mu.Unlock()
	if r != nil {
		r.cancel()
		if r.chain != nil {
			r.chain.Close()
		}
	}
}

// Start loads stored hosts and begins collecting.
func (s *Service) Start(ctx context.Context) error {
	s.root = ctx
	rows, err := s.DB.QueryContext(ctx, `SELECT host_id,label,address,enc_hops,thresholds,ssl_domains FROM mon_hosts WHERE enabled=1`)
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var c Config
		var enc []byte
		var th, dom string
		if err := rows.Scan(&c.HostID, &c.Label, &c.Address, &enc, &th, &dom); err != nil {
			return err
		}
		plain, err := s.Env.Open(enc, []byte("mon:"+c.HostID))
		if err != nil {
			s.Log.Error("monitor credentials unreadable (KEK changed?)", "host", c.HostID)
			continue
		}
		_ = json.Unmarshal(plain, &c.Hops)
		_ = json.Unmarshal([]byte(th), &c.Thresholds)
		_ = json.Unmarshal([]byte(dom), &c.SSLDomains)
		s.start(c)
	}
	return rows.Err()
}

// Wait blocks until collectors have stopped (tests, shutdown).
func (s *Service) Wait() { s.wg.Wait() }

func (s *Service) start(c Config) {
	s.stop(c.HostID)
	c.Hops = slices.Clone(c.Hops) // the caller may keep mutating its copy
	base := s.root
	if base == nil {
		base = context.Background()
	}
	ctx, cancel := context.WithCancel(base)
	r := &run{cfg: c, enabled: true, cancel: cancel}
	s.mu.Lock()
	s.hosts[c.HostID] = r
	s.mu.Unlock()
	s.wg.Add(1)
	go func() {
		defer s.wg.Done()
		s.loop(ctx, r)
	}()
}

func (s *Service) loop(ctx context.Context, r *run) {
	s.collect(ctx, r)
	t := time.NewTicker(s.Light)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			s.collect(ctx, r)
		}
	}
}

func (s *Service) exec(ctx context.Context, r *run, script string) (string, error) {
	if r.chain == nil {
		ch, err := sshx.Dial(ctx, toHops(r.cfg.Hops), s.SSH.Policy, nil, 10*time.Second)
		if err != nil {
			return "", err
		}
		r.chain = ch
	}
	sess, err := r.chain.Target().NewSession()
	if err != nil {
		r.chain.Close()
		r.chain = nil
		return "", err
	}
	defer func() { _ = sess.Close() }()
	var out bytes.Buffer
	sess.Stdout = &limited{w: &out, max: 4 << 20}
	done := make(chan error, 1)
	go func() { done <- sess.Run(script) }()
	select {
	case err = <-done:
	case <-time.After(45 * time.Second):
		_ = sess.Close()
		r.chain.Close()
		r.chain = nil
		return "", context.DeadlineExceeded
	case <-ctx.Done():
		return "", ctx.Err()
	}
	// Scripts may exit non-zero because optional tools are missing; the output is what matters.
	if out.Len() == 0 && err != nil {
		return "", err
	}
	return out.String(), nil
}

type limited struct {
	w   *bytes.Buffer
	max int
}

func (l *limited) Write(p []byte) (int, error) {
	if l.w.Len()+len(p) > l.max {
		p = p[:max(0, l.max-l.w.Len())]
	}
	return l.w.Write(p)
}

func (s *Service) collect(ctx context.Context, r *run) {
	at := s.now()
	out, err := s.exec(ctx, r, LightScript)
	if ctx.Err() != nil {
		return
	}
	if err != nil {
		s.mu.Lock()
		r.failures++
		f := r.failures
		s.mu.Unlock()
		s.Log.Debug("monitor collect failed", "host", r.cfg.HostID, "n", f)
		s.evaluate(ctx, r, nil)
		return
	}
	raw := Parse(out, at)
	heavyDue := r.ticks%int(HeavyEvery/s.Light) == 0 || r.heavy == nil
	r.ticks++
	if heavyDue {
		if hout, herr := s.exec(ctx, r, HeavyScript); herr == nil {
			h := Parse(hout, at)
			s.mu.Lock()
			r.heavy = &h
			s.mu.Unlock()
			s.saveHeavy(ctx, r.cfg.HostID, &h)
		}
	}
	sample := Derive(r.prev, &raw)
	if r.heavy != nil {
		for _, d := range r.heavy.Disks { // disk usage comes from the heavy collection
			if d.Total > 0 {
				if p := 100 * float64(d.Used) / float64(d.Total); p > sample.DiskPct {
					sample.DiskPct, sample.HasDisk = p, true
				}
			}
		}
	}
	// A Raw without hostname/os is merged from the heavy snapshot for display.
	s.mu.Lock()
	r.prev = &raw
	r.last = &sample
	r.failures = 0
	r.lastOK = at
	s.mu.Unlock()
	s.store(ctx, r, sample)
	s.evaluate(ctx, r, &sample)
}

func (s *Service) evaluate(ctx context.Context, r *run, sample *Sample) {
	s.mu.Lock()
	fails, heavy := r.failures, r.heavy
	var smp Sample
	if sample != nil {
		smp = *sample
	} else if r.last != nil {
		smp = *r.last
	}
	s.mu.Unlock()
	cores := 0
	if heavy != nil {
		cores = heavy.Cores
	}
	conds := HostConditions(r.cfg.Thresholds, r.cfg.Label, smp, cores, heavy, fails)
	for _, d := range r.cfg.SSLDomains {
		if days, err := s.sslDays(ctx, d); err == nil {
			conds = append(conds, SSLCondition(r.cfg.HostID, d, days, r.cfg.Thresholds.WithDefaults().SSLDays))
		}
	}
	for _, ev := range s.Engine.Eval(r.cfg.HostID, conds) {
		sev := ev.Severity
		if ev.Firing && strings.HasPrefix(strings.TrimPrefix(ev.Key, r.cfg.HostID+"|"), "ssl") {
			sev = "warning"
		}
		s.Notifier.Notify(ctx, "monitor", sev, ev.Title, ev.Body, r.cfg.HostID)
	}
}

func (s *Service) sslDays(ctx context.Context, domain string) (int, error) {
	if s.SSL != nil {
		return s.SSL(ctx, domain)
	}
	return CertDays(ctx, domain, s.SSH.Policy.AllowLoopback)
}

func (s *Service) saveHeavy(ctx context.Context, id string, h *Raw) {
	b, _ := json.Marshal(h)
	_, _ = s.DB.ExecContext(ctx, `INSERT INTO mon_heavy(host_id,at,data) VALUES(?,?,?) ON CONFLICT(host_id) DO UPDATE SET at=excluded.at, data=excluded.data`, id, h.At.Unix(), string(b))
}

func (s *Service) loadHeavy(ctx context.Context, id string) *Raw {
	var data string
	if err := s.DB.QueryRowContext(ctx, `SELECT data FROM mon_heavy WHERE host_id=?`, id).Scan(&data); err != nil {
		return nil
	}
	var h Raw
	if json.Unmarshal([]byte(data), &h) != nil {
		return nil
	}
	return &h
}

// store writes the 30 s sample and, when buckets close, the 5 min and 1 h rollups; then prunes by retention.
func (s *Service) store(ctx context.Context, r *run, smp Sample) {
	put := func(res int, x Sample) {
		b, _ := json.Marshal(x)
		_, _ = s.DB.ExecContext(ctx, `INSERT OR REPLACE INTO mon_samples(host_id,res,ts,data) VALUES(?,?,?,?)`, r.cfg.HostID, res, x.TS, string(b))
	}
	put(30, smp)
	s.mu.Lock()
	r.acc = append(r.acc, smp)
	var roll5, roll60 []Sample
	if len(r.acc) > 1 && r.acc[0].TS/300 != smp.TS/300 {
		closed := r.acc[:len(r.acc)-1]
		roll5 = Bucket(closed, 5*time.Minute)
		r.acc = []Sample{smp}
		r.acc5 = append(r.acc5, roll5...)
		if len(r.acc5) > 1 && r.acc5[0].TS/3600 != r.acc5[len(r.acc5)-1].TS/3600 {
			first := r.acc5[0].TS / 3600
			var done, rest []Sample
			for _, x := range r.acc5 {
				if x.TS/3600 == first {
					done = append(done, x)
				} else {
					rest = append(rest, x)
				}
			}
			roll60 = Bucket(done, time.Hour)
			r.acc5 = rest
		}
	}
	s.mu.Unlock()
	for _, x := range roll5 {
		put(300, x)
	}
	for _, x := range roll60 {
		put(3600, x)
	}
	if smp.TS%600 < int64(LightEvery.Seconds()) { // prune about every 10 minutes
		now := s.now().Unix()
		_, _ = s.DB.ExecContext(ctx, `DELETE FROM mon_samples WHERE host_id=? AND ((res=30 AND ts<?) OR (res=300 AND ts<?) OR (res=3600 AND ts<?))`,
			r.cfg.HostID, now-24*3600, now-7*86400, now-30*86400)
	}
}

// Metrics returns history (MON-08): "24h" at 30 s, "7d" at 5 min, "30d" at 1 h.
func (s *Service) Metrics(ctx context.Context, hostID, rng string) ([]Sample, error) {
	res, span := 30, 24*time.Hour
	switch rng {
	case "7d":
		res, span = 300, 7*24*time.Hour
	case "30d":
		res, span = 3600, 30*24*time.Hour
	case "24h", "":
	default:
		return nil, fmt.Errorf("monitor: bad range")
	}
	if !s.exists(ctx, hostID) {
		return nil, ErrNotFound
	}
	rows, err := s.DB.QueryContext(ctx, `SELECT data FROM mon_samples WHERE host_id=? AND res=? AND ts>=? ORDER BY ts`, hostID, res, s.now().Add(-span).Unix())
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []Sample{}
	for rows.Next() {
		var d string
		var x Sample
		if rows.Scan(&d) == nil && json.Unmarshal([]byte(d), &x) == nil {
			out = append(out, x)
		}
	}
	return out, rows.Err()
}

func (s *Service) exists(ctx context.Context, id string) bool {
	var n int
	_ = s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM mon_hosts WHERE host_id=?`, id).Scan(&n)
	return n == 1
}

// List summarises every monitored host, problems first (MON-09).
func (s *Service) List(ctx context.Context) ([]HostStatus, error) {
	rows, err := s.DB.QueryContext(ctx, `SELECT host_id,label,address,enabled,thresholds,ssl_domains FROM mon_hosts`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	var out []HostStatus
	for rows.Next() {
		var h HostStatus
		var en int
		var th, dom string
		if err := rows.Scan(&h.HostID, &h.Label, &h.Address, &en, &th, &dom); err != nil {
			return nil, err
		}
		h.Enabled = en == 1
		_ = json.Unmarshal([]byte(th), &h.Thresholds)
		h.Thresholds = h.Thresholds.WithDefaults()
		_ = json.Unmarshal([]byte(dom), &h.SSLDomains)
		out = append(out, h)
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	for i := range out {
		s.fill(ctx, &out[i])
	}
	rank := map[string]int{"unreachable": 0, "danger": 1, "warning": 2, "pending": 3, "ok": 4}
	sort.SliceStable(out, func(i, j int) bool { return rank[out[i].State] < rank[out[j].State] })
	return out, nil
}

// Get returns one host's status.
func (s *Service) Get(ctx context.Context, id string) (*HostStatus, error) {
	list, err := s.List(ctx)
	if err != nil {
		return nil, err
	}
	for i := range list {
		if list[i].HostID == id {
			return &list[i], nil
		}
	}
	return nil, ErrNotFound
}

func (s *Service) fill(ctx context.Context, h *HostStatus) {
	s.mu.Lock()
	r := s.hosts[h.HostID]
	var heavy *Raw
	if r != nil {
		heavy = r.heavy
		if r.last != nil {
			c := *r.last
			h.Sample = &c
		}
		h.Failures = r.failures
		h.LastOK = r.lastOK.Unix()
	}
	s.mu.Unlock()
	if heavy == nil {
		heavy = s.loadHeavy(ctx, h.HostID)
	}
	if heavy != nil {
		h.HeavyAt = heavy.At.Unix()
		h.OS, h.CPUModel, h.Cores = heavy.OS, heavy.CPUModel, heavy.Cores
		h.Disks, h.Procs, h.ProcsMem, h.Listen = heavy.Disks, heavy.Procs, heavy.ProcsMem, heavy.Listen
		sec := heavy.Security
		h.Security = &sec
		for _, sv := range heavy.Services {
			if sv.Active == "failed" {
				h.ServiceDown++
			}
		}
		h.Containers = len(heavy.Docker)
	}
	h.Firing, h.AlertSince = s.Engine.Firing(h.HostID)
	if h.Firing == nil {
		h.Firing = []string{}
	}
	switch {
	case r == nil || (h.Sample == nil && h.Failures == 0):
		h.State = "pending"
	case h.Failures >= h.Thresholds.FailuresToDown:
		h.State = "unreachable"
	case len(h.Firing) > 0:
		h.State = "danger"
	case h.Failures > 0 || h.ServiceDown > 0:
		h.State = "warning"
	default:
		h.State = "ok"
	}
}

// Services returns the latest systemd units; Containers the latest Docker snapshot.
func (s *Service) Services(ctx context.Context, id string) ([]Unit, error) {
	h, err := s.snapshot(ctx, id)
	if err != nil {
		return nil, err
	}
	return h.Services, nil
}

// Containers returns the latest Docker snapshot.
func (s *Service) Containers(ctx context.Context, id string) ([]Container, error) {
	h, err := s.snapshot(ctx, id)
	if err != nil {
		return nil, err
	}
	return h.Docker, nil
}

func (s *Service) snapshot(ctx context.Context, id string) (*Raw, error) {
	if !s.exists(ctx, id) {
		return nil, ErrNotFound
	}
	s.mu.Lock()
	if r := s.hosts[id]; r != nil && r.heavy != nil {
		h := r.heavy
		s.mu.Unlock()
		return h, nil
	}
	s.mu.Unlock()
	if h := s.loadHeavy(ctx, id); h != nil {
		return h, nil
	}
	return &Raw{}, nil
}

// SetThresholds updates per-host alert settings (MON-06).
func (s *Service) SetThresholds(ctx context.Context, id string, t Thresholds, domains []string) error {
	if !s.exists(ctx, id) {
		return ErrNotFound
	}
	th, _ := json.Marshal(t)
	dom, _ := json.Marshal(domains)
	if _, err := s.DB.ExecContext(ctx, `UPDATE mon_hosts SET thresholds=?, ssl_domains=?, updated_at=? WHERE host_id=?`, string(th), string(dom), s.now().Unix(), id); err != nil {
		return err
	}
	s.mu.Lock()
	if r := s.hosts[id]; r != nil {
		r.cfg.Thresholds, r.cfg.SSLDomains = t, domains
	}
	s.mu.Unlock()
	return nil
}

// Registered lists host ids that have monitoring configured.
func (s *Service) Registered(ctx context.Context) ([]string, error) {
	rows, err := s.DB.QueryContext(ctx, `SELECT host_id FROM mon_hosts`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	var out []string
	for rows.Next() {
		var id string
		if rows.Scan(&id) == nil {
			out = append(out, id)
		}
	}
	return out, rows.Err()
}
