package monitor

import (
	"context"
	"crypto/tls"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptrace"
	"net/netip"
	"net/url"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/google/uuid"
)

// UptimeConfig is one website monitor (UP-01).
type UptimeConfig struct {
	ID           string            `json:"id"`
	Name         string            `json:"name"`
	URL          string            `json:"url"`
	Method       string            `json:"method"` // GET | HEAD
	IntervalMin  int               `json:"intervalMin"`
	TimeoutSec   int               `json:"timeoutSec"`
	ExpectStatus []int             `json:"expectStatus"` // empty = 200–399
	Keyword      string            `json:"keyword"`
	KeywordMode  string            `json:"keywordMode"` // present | absent
	Headers      map[string]string `json:"headers"`
	HostID       string            `json:"hostId"`
	Enabled      bool              `json:"enabled"`
}

// CheckResult is one measurement (UP-02).
type CheckResult struct {
	TS        int64  `json:"ts"`
	OK        bool   `json:"ok"`
	Status    int    `json:"status"`
	TotalMS   int    `json:"totalMs"`
	DNSMS     int    `json:"dnsMs"`
	TCPMS     int    `json:"tcpMs"`
	TLSMS     int    `json:"tlsMs"`
	TTFBMS    int    `json:"ttfbMs"`
	IP        string `json:"ip"`
	Err       string `json:"error,omitempty"`
	CertExp   int64  `json:"-"`
	Issuer    string `json:"-"`
	SubjectOK bool   `json:"-"`
}

// ErrBadURL is returned for URLs that are not plain http(s) to a public host.
var ErrBadURL = errors.New("monitor: invalid url")

// ValidateUptime checks and normalises a config.
func ValidateUptime(c *UptimeConfig) error {
	u, err := url.Parse(c.URL)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" || u.User != nil {
		return ErrBadURL
	}
	if c.Method != "GET" && c.Method != "HEAD" {
		c.Method = "GET"
	}
	switch c.IntervalMin {
	case 1, 5, 15:
	default:
		c.IntervalMin = 5
	}
	if c.TimeoutSec <= 0 || c.TimeoutSec > 60 {
		c.TimeoutSec = 10
	}
	if c.KeywordMode != "absent" {
		c.KeywordMode = "present"
	}
	if len(c.Headers) > 10 {
		return ErrBadURL
	}
	for k, v := range c.Headers {
		if strings.ContainsAny(k+v, "\r\n") || len(k) > 100 || len(v) > 1000 {
			return ErrBadURL
		}
	}
	return nil
}

// publicOnly rejects non-public destinations after DNS resolution (website checks are for public sites; this keeps
// the feature from probing the gateway's own network or cloud metadata).
func publicOnly(allowLoopback bool) func(network, address string, c syscall.RawConn) error {
	return func(_, address string, _ syscall.RawConn) error {
		host, _, err := net.SplitHostPort(address)
		if err != nil {
			return ErrBadURL
		}
		ip, err := netip.ParseAddr(host)
		if err != nil {
			return ErrBadURL
		}
		ip = ip.Unmap()
		if ip.IsLoopback() && allowLoopback {
			return nil
		}
		if ip.IsLoopback() || ip.IsPrivate() || ip.IsLinkLocalUnicast() || ip.IsLinkLocalMulticast() || ip.IsMulticast() || ip.IsUnspecified() {
			return ErrBadURL
		}
		return nil
	}
}

// RunCheck performs one check with phase timings and TLS details.
func RunCheck(ctx context.Context, c UptimeConfig, allowLoopback bool, rootCAs func() *tls.Config) CheckResult {
	res := CheckResult{TS: time.Now().Unix()}
	ctx, cancel := context.WithTimeout(ctx, time.Duration(c.TimeoutSec)*time.Second)
	defer cancel()
	var dnsStart, connStart, tlsStart, wroteAt time.Time
	var dnsDur, tcpDur, tlsDur, ttfb time.Duration
	trace := &httptrace.ClientTrace{
		DNSStart:          func(httptrace.DNSStartInfo) { dnsStart = time.Now() },
		DNSDone:           func(httptrace.DNSDoneInfo) { dnsDur = time.Since(dnsStart) },
		ConnectStart:      func(_, _ string) { connStart = time.Now() },
		ConnectDone:       func(_, _ string, _ error) { tcpDur = time.Since(connStart) },
		TLSHandshakeStart: func() { tlsStart = time.Now() },
		TLSHandshakeDone: func(st tls.ConnectionState, _ error) {
			tlsDur = time.Since(tlsStart)
			if len(st.PeerCertificates) > 0 {
				res.CertExp = st.PeerCertificates[0].NotAfter.Unix()
				res.Issuer = st.PeerCertificates[0].Issuer.CommonName
				res.SubjectOK = st.PeerCertificates[0].VerifyHostname(st.ServerName) == nil
			}
		},
		GotConn:              func(info httptrace.GotConnInfo) { res.IP = hostOf(info.Conn.RemoteAddr().String()) },
		WroteRequest:         func(httptrace.WroteRequestInfo) { wroteAt = time.Now() },
		GotFirstResponseByte: func() { ttfb = time.Since(wroteAt) },
	}
	dialer := &net.Dialer{Timeout: time.Duration(c.TimeoutSec) * time.Second, ControlContext: func(_ context.Context, n, a string, rc syscall.RawConn) error {
		return publicOnly(allowLoopback)(n, a, rc)
	}}
	tr := &http.Transport{DialContext: dialer.DialContext, DisableKeepAlives: true, ForceAttemptHTTP2: true, TLSHandshakeTimeout: 10 * time.Second}
	if rootCAs != nil {
		tr.TLSClientConfig = rootCAs()
	}
	client := &http.Client{Transport: tr, CheckRedirect: func(_ *http.Request, via []*http.Request) error {
		if len(via) >= 5 {
			return http.ErrUseLastResponse
		}
		return nil
	}}
	req, err := http.NewRequestWithContext(httptrace.WithClientTrace(ctx, trace), c.Method, c.URL, nil)
	if err != nil {
		res.Err = "bad_url"
		return res
	}
	req.Header.Set("User-Agent", "Nyxholm-Uptime/1")
	for k, v := range c.Headers {
		req.Header.Set(k, v)
	}
	start := time.Now()
	resp, err := client.Do(req)
	if err != nil {
		res.TotalMS = int(time.Since(start).Milliseconds())
		res.Err = classify(err)
		return res
	}
	defer func() { _ = resp.Body.Close() }()
	var body []byte
	if c.Keyword != "" && c.Method == "GET" {
		body, _ = io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	} else {
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 1<<20))
	}
	res.TotalMS = int(time.Since(start).Milliseconds())
	res.Status, res.DNSMS, res.TCPMS, res.TLSMS, res.TTFBMS = resp.StatusCode, int(dnsDur.Milliseconds()), int(tcpDur.Milliseconds()), int(tlsDur.Milliseconds()), int(ttfb.Milliseconds())
	ok := resp.StatusCode >= 200 && resp.StatusCode < 400
	if len(c.ExpectStatus) > 0 {
		ok = false
		for _, s := range c.ExpectStatus {
			if s == resp.StatusCode {
				ok = true
			}
		}
	}
	if !ok {
		res.Err = fmt.Sprintf("status_%d", resp.StatusCode)
	} else if c.Keyword != "" && c.Method == "GET" {
		has := strings.Contains(string(body), c.Keyword)
		if (c.KeywordMode == "present") != has {
			ok, res.Err = false, "keyword"
		}
	}
	res.OK = ok
	return res
}

func hostOf(a string) string {
	h, _, err := net.SplitHostPort(a)
	if err != nil {
		return a
	}
	return h
}

func classify(err error) string {
	var ne net.Error
	switch {
	case errors.Is(err, ErrBadURL):
		return "blocked"
	case errors.Is(err, context.DeadlineExceeded), errors.As(err, &ne) && ne.Timeout():
		return "timeout"
	case strings.Contains(err.Error(), "no such host"):
		return "dns"
	case strings.Contains(err.Error(), "x509") || strings.Contains(err.Error(), "tls:"):
		return "tls"
	case strings.Contains(err.Error(), "refused"):
		return "refused"
	}
	return "error"
}

// Uptime runs the website monitors (UP-01..07).
type Uptime struct {
	DB            *sql.DB
	Notifier      *Notifier
	Engine        *Engine
	AllowLoopback bool
	TLS           func() *tls.Config // tests inject a trust store
	Recheck       time.Duration      // wait before confirming a failure (UP-04); 30 s by default
	TickOverride  time.Duration      // tests only

	mu      sync.Mutex
	cancels map[string]context.CancelFunc
	fails   map[string]int
	open    map[string]string // monitor id -> open incident id
	wg      sync.WaitGroup
	root    context.Context
}

// NewUptime creates the runner.
func NewUptime(db *sql.DB, n *Notifier) *Uptime {
	return &Uptime{DB: db, Notifier: n, Engine: NewEngine(nil), Recheck: 30 * time.Second, cancels: map[string]context.CancelFunc{}, fails: map[string]int{}, open: map[string]string{}}
}

// Save creates or updates a monitor and (re)schedules it.
func (u *Uptime) Save(ctx context.Context, c UptimeConfig) (UptimeConfig, error) {
	if err := ValidateUptime(&c); err != nil {
		return c, err
	}
	if c.ID == "" {
		c.ID = uuid.NewString()
	}
	b, _ := json.Marshal(c)
	en := 0
	if c.Enabled {
		en = 1
	}
	if _, err := u.DB.ExecContext(ctx, `INSERT INTO up_monitors(id,data,enabled,created_at) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data, enabled=excluded.enabled`, c.ID, string(b), en, time.Now().Unix()); err != nil {
		return c, err
	}
	u.schedule(c)
	return c, nil
}

// Delete removes a monitor with its history.
func (u *Uptime) Delete(ctx context.Context, id string) error {
	u.unschedule(id)
	for _, q := range []string{`DELETE FROM up_monitors WHERE id=?`, `DELETE FROM up_checks WHERE monitor_id=?`, `DELETE FROM up_incidents WHERE monitor_id=?`, `DELETE FROM up_ssl WHERE monitor_id=?`} {
		if _, err := u.DB.ExecContext(ctx, q, id); err != nil {
			return err
		}
	}
	return nil
}

// Start schedules every enabled monitor.
func (u *Uptime) Start(ctx context.Context) error {
	u.root = ctx
	list, err := u.List(ctx)
	if err != nil {
		return err
	}
	for _, m := range list {
		if m.Enabled {
			u.schedule(m.UptimeConfig)
		}
	}
	return nil
}

// Wait blocks until all schedulers stop.
func (u *Uptime) Wait() { u.wg.Wait() }

func (u *Uptime) unschedule(id string) {
	u.mu.Lock()
	if c := u.cancels[id]; c != nil {
		c()
	}
	delete(u.cancels, id)
	u.mu.Unlock()
}

func (u *Uptime) schedule(c UptimeConfig) {
	u.unschedule(c.ID)
	if !c.Enabled {
		return
	}
	base := u.root
	if base == nil {
		base = context.Background()
	}
	ctx, cancel := context.WithCancel(base)
	u.mu.Lock()
	u.cancels[c.ID] = cancel
	u.mu.Unlock()
	u.wg.Add(1)
	go func() {
		defer u.wg.Done()
		every := time.Duration(c.IntervalMin) * time.Minute
		if u.TickOverride > 0 {
			every = u.TickOverride
		}
		u.CheckOnce(ctx, c)
		t := time.NewTicker(every)
		defer t.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-t.C:
				u.CheckOnce(ctx, c)
			}
		}
	}()
}

// CheckOnce runs a check, confirms failures once (UP-04) and manages incidents and alerts.
func (u *Uptime) CheckOnce(ctx context.Context, c UptimeConfig) CheckResult {
	r := RunCheck(ctx, c, u.AllowLoopback, u.TLS)
	if !r.OK && ctx.Err() == nil {
		select {
		case <-time.After(u.Recheck):
			r2 := RunCheck(ctx, c, u.AllowLoopback, u.TLS)
			u.record(ctx, c, r) // keep the first failure in history too
			r = r2
		case <-ctx.Done():
			return r
		}
	}
	r.TS = time.Now().Unix()
	u.record(ctx, c, r)
	u.apply(ctx, c, r)
	return r
}

func b2i(b bool) int {
	if b {
		return 1
	}
	return 0
}

func (u *Uptime) record(ctx context.Context, c UptimeConfig, r CheckResult) {
	if _, err := u.DB.ExecContext(ctx, `INSERT OR REPLACE INTO up_checks(monitor_id,ts,ok,status,total_ms,dns_ms,tcp_ms,tls_ms,ttfb_ms,ip,err) VALUES(?,?,?,?,?,?,?,?,?,?,?)`,
		c.ID, r.TS, b2i(r.OK), r.Status, r.TotalMS, r.DNSMS, r.TCPMS, r.TLSMS, r.TTFBMS, r.IP, r.Err); err != nil {
		return
	}
	if r.CertExp > 0 {
		_, _ = u.DB.ExecContext(ctx, `INSERT INTO up_ssl(monitor_id,not_after,issuer,name_ok,checked_at) VALUES(?,?,?,?,?) ON CONFLICT(monitor_id) DO UPDATE SET not_after=excluded.not_after, issuer=excluded.issuer, name_ok=excluded.name_ok, checked_at=excluded.checked_at`,
			c.ID, r.CertExp, r.Issuer, b2i(r.SubjectOK), r.TS)
	}
	_, _ = u.DB.ExecContext(ctx, `DELETE FROM up_checks WHERE monitor_id=? AND ts<?`, c.ID, time.Now().Add(-30*24*time.Hour).Unix())
}

func (u *Uptime) apply(ctx context.Context, c UptimeConfig, r CheckResult) {
	u.mu.Lock()
	incident := u.open[c.ID]
	u.mu.Unlock()
	if incident == "" { // survive restarts: an incident left open in the database stays open
		var id string
		if u.DB.QueryRowContext(ctx, `SELECT id FROM up_incidents WHERE monitor_id=? AND ended_at IS NULL`, c.ID).Scan(&id) == nil {
			incident = id
		}
	}
	conds := []Condition{{Rule: "down", Active: !r.OK, Title: c.Name + " is down", Body: fmt.Sprintf("%s: %s", c.URL, orStr(r.Err, "check failed"))}}
	if r.CertExp > 0 {
		days := int(time.Until(time.Unix(r.CertExp, 0)).Hours() / 24)
		conds = append(conds, Condition{Rule: "ssl", Active: days < 14, Title: fmt.Sprintf("%s: certificate expires in %d days", c.Name, max(days, 0)), Body: c.URL})
	}
	for _, ev := range u.Engine.Eval(c.ID, conds) {
		sev := ev.Severity
		u.Notifier.Notify(ctx, "uptime", sev, ev.Title, ev.Body, "uptime:"+c.ID)
	}
	switch {
	case !r.OK && incident == "":
		id := uuid.NewString()
		_, _ = u.DB.ExecContext(ctx, `INSERT INTO up_incidents(id,monitor_id,started_at,cause) VALUES(?,?,?,?)`, id, c.ID, r.TS, r.Err)
		u.mu.Lock()
		u.open[c.ID] = id
		u.mu.Unlock()
	case r.OK && incident != "":
		_, _ = u.DB.ExecContext(ctx, `UPDATE up_incidents SET ended_at=? WHERE id=?`, r.TS, incident)
		u.mu.Lock()
		delete(u.open, c.ID)
		u.mu.Unlock()
	}
}

func orStr(s, d string) string {
	if s == "" {
		return d
	}
	return s
}

// UptimeStatus is the list row (UP-05).
type UptimeStatus struct {
	UptimeConfig
	Up         bool         `json:"up"`
	Last       *CheckResult `json:"last,omitempty"`
	Uptime24h  float64      `json:"uptime24h"`
	Uptime7d   float64      `json:"uptime7d"`
	Uptime30d  float64      `json:"uptime30d"`
	Spark      []int        `json:"spark"`
	CertExp    int64        `json:"certExpires,omitempty"`
	Issuer     string       `json:"issuer,omitempty"`
	NameOK     bool         `json:"nameOk"`
	Incidents  int          `json:"openIncidents"`
	IncidentID string       `json:"incidentId,omitempty"`
}

// List returns every monitor with live statistics.
func (u *Uptime) List(ctx context.Context) ([]UptimeStatus, error) {
	rows, err := u.DB.QueryContext(ctx, `SELECT data FROM up_monitors ORDER BY created_at`)
	if err != nil {
		return nil, err
	}
	var cfgs []UptimeConfig
	for rows.Next() {
		var d string
		var c UptimeConfig
		if rows.Scan(&d) == nil && json.Unmarshal([]byte(d), &c) == nil {
			cfgs = append(cfgs, c)
		}
	}
	_ = rows.Close()
	out := make([]UptimeStatus, 0, len(cfgs))
	now := time.Now().Unix()
	for _, c := range cfgs {
		st := UptimeStatus{UptimeConfig: c, Spark: []int{}}
		pct := func(from int64) float64 {
			var n, ok int
			_ = u.DB.QueryRowContext(ctx, `SELECT COUNT(*), COALESCE(SUM(ok),0) FROM up_checks WHERE monitor_id=? AND ts>=?`, c.ID, from).Scan(&n, &ok)
			if n == 0 {
				return 0
			}
			return 100 * float64(ok) / float64(n)
		}
		st.Uptime24h, st.Uptime7d, st.Uptime30d = pct(now-86400), pct(now-7*86400), pct(now-30*86400)
		var last CheckResult
		var ok int
		if u.DB.QueryRowContext(ctx, `SELECT ts,ok,status,total_ms,dns_ms,tcp_ms,tls_ms,ttfb_ms,ip,err FROM up_checks WHERE monitor_id=? ORDER BY ts DESC LIMIT 1`, c.ID).
			Scan(&last.TS, &ok, &last.Status, &last.TotalMS, &last.DNSMS, &last.TCPMS, &last.TLSMS, &last.TTFBMS, &last.IP, &last.Err) == nil {
			last.OK = ok == 1
			st.Last, st.Up = &last, last.OK
		}
		if r, err := u.DB.QueryContext(ctx, `SELECT total_ms FROM (SELECT ts,total_ms FROM up_checks WHERE monitor_id=? AND ok=1 ORDER BY ts DESC LIMIT 60) ORDER BY ts`, c.ID); err == nil {
			for r.Next() {
				var ms int
				if r.Scan(&ms) == nil {
					st.Spark = append(st.Spark, ms)
				}
			}
			_ = r.Close()
		}
		var nameOK int
		_ = u.DB.QueryRowContext(ctx, `SELECT not_after, issuer, name_ok FROM up_ssl WHERE monitor_id=?`, c.ID).Scan(&st.CertExp, &st.Issuer, &nameOK)
		st.NameOK = nameOK == 1
		_ = u.DB.QueryRowContext(ctx, `SELECT COUNT(*), COALESCE(MAX(id),'') FROM up_incidents WHERE monitor_id=? AND ended_at IS NULL`, c.ID).Scan(&st.Incidents, &st.IncidentID)
		out = append(out, st)
	}
	return out, nil
}

// Incident is one outage.
type Incident struct {
	ID        string `json:"id"`
	MonitorID string `json:"monitorId"`
	Started   int64  `json:"startedAt"`
	Ended     int64  `json:"endedAt,omitempty"`
	Duration  int64  `json:"durationSec"`
	Cause     string `json:"cause"`
}

// Incidents lists outages, newest first.
func (u *Uptime) Incidents(ctx context.Context, monitorID string, limit int) ([]Incident, error) {
	q := `SELECT id, monitor_id, started_at, COALESCE(ended_at,0), cause FROM up_incidents`
	args := []any{}
	if monitorID != "" {
		q += ` WHERE monitor_id=?`
		args = append(args, monitorID)
	}
	rows, err := u.DB.QueryContext(ctx, q+` ORDER BY started_at DESC LIMIT ?`, append(args, limit)...)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []Incident{}
	for rows.Next() {
		var i Incident
		if rows.Scan(&i.ID, &i.MonitorID, &i.Started, &i.Ended, &i.Cause) == nil {
			end := i.Ended
			if end == 0 {
				end = time.Now().Unix()
			}
			i.Duration = end - i.Started
			out = append(out, i)
		}
	}
	return out, rows.Err()
}

// Checks returns raw check history for the range ("24h" | "7d" | "30d").
func (u *Uptime) Checks(ctx context.Context, id, rng string) ([]CheckResult, error) {
	span := 24 * time.Hour
	switch rng {
	case "7d":
		span = 7 * 24 * time.Hour
	case "30d":
		span = 30 * 24 * time.Hour
	}
	rows, err := u.DB.QueryContext(ctx, `SELECT ts,ok,status,total_ms,dns_ms,tcp_ms,tls_ms,ttfb_ms,ip,err FROM up_checks WHERE monitor_id=? AND ts>=? ORDER BY ts`, id, time.Now().Add(-span).Unix())
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []CheckResult{}
	for rows.Next() {
		var c CheckResult
		var ok int
		if rows.Scan(&c.TS, &ok, &c.Status, &c.TotalMS, &c.DNSMS, &c.TCPMS, &c.TLSMS, &c.TTFBMS, &c.IP, &c.Err) == nil {
			c.OK = ok == 1
			out = append(out, c)
		}
	}
	return out, rows.Err()
}
