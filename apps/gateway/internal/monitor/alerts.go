package monitor

import (
	"fmt"
	"sync"
	"time"
)

// Thresholds are the per-host alert settings (MON-06); zero values fall back to the defaults.
type Thresholds struct {
	DiskPct        float64  `json:"diskPct"`
	MemPct         float64  `json:"memPct"`
	MemForSec      int      `json:"memForSec"`
	LoadFactor     float64  `json:"loadFactor"`
	LoadForSec     int      `json:"loadForSec"`
	FailuresToDown int      `json:"failuresToDown"`
	SSLDays        int      `json:"sslDays"`
	Important      []string `json:"important"` // service or container names that must be running
}

// DefaultThresholds are the blueprint defaults.
func DefaultThresholds() Thresholds {
	return Thresholds{DiskPct: 90, MemPct: 90, MemForSec: 300, LoadFactor: 2, LoadForSec: 600, FailuresToDown: 3, SSLDays: 14}
}

// WithDefaults fills zero fields.
func (t Thresholds) WithDefaults() Thresholds {
	d := DefaultThresholds()
	if t.DiskPct <= 0 {
		t.DiskPct = d.DiskPct
	}
	if t.MemPct <= 0 {
		t.MemPct = d.MemPct
	}
	if t.MemForSec <= 0 {
		t.MemForSec = d.MemForSec
	}
	if t.LoadFactor <= 0 {
		t.LoadFactor = d.LoadFactor
	}
	if t.LoadForSec <= 0 {
		t.LoadForSec = d.LoadForSec
	}
	if t.FailuresToDown <= 0 {
		t.FailuresToDown = d.FailuresToDown
	}
	if t.SSLDays <= 0 {
		t.SSLDays = d.SSLDays
	}
	return t
}

// Cooldown between repeat notifications for the same firing rule (MON-07).
const Cooldown = 24 * time.Hour

// Condition is one rule evaluation result.
type Condition struct {
	Rule   string // disk | mem | load | important | down | ssl | uptime:<id> | backup:<id> ...
	Active bool
	For    time.Duration // condition must hold this long before it fires
	Title  string
	Body   string
}

// Event is what the engine asks the notifier to send.
type Event struct {
	Key      string
	Firing   bool // false = recovered
	Title    string
	Body     string
	Severity string // warning | danger | success
}

type ruleState struct {
	activeSince  time.Time
	firing       bool
	lastNotify   time.Time
	lastRecovery time.Time
}

// Engine tracks rule state across evaluations and emits events (with cooldown and recovery).
type Engine struct {
	mu    sync.Mutex
	state map[string]*ruleState
	now   func() time.Time
}

// NewEngine returns an engine.
func NewEngine(now func() time.Time) *Engine {
	if now == nil {
		now = time.Now
	}
	return &Engine{state: map[string]*ruleState{}, now: now}
}

// Eval processes conditions for one scope (e.g. a host id) and returns events to send.
func (e *Engine) Eval(scope string, conds []Condition) []Event {
	e.mu.Lock()
	defer e.mu.Unlock()
	var out []Event
	now := e.now()
	for _, c := range conds {
		key := scope + "|" + c.Rule
		st := e.state[key]
		if st == nil {
			st = &ruleState{}
			e.state[key] = st
		}
		switch {
		case c.Active:
			if st.activeSince.IsZero() {
				st.activeSince = now
			}
			if now.Sub(st.activeSince) < c.For {
				continue
			}
			st.firing = true
			if st.lastNotify.IsZero() || now.Sub(st.lastNotify) >= Cooldown {
				st.lastNotify = now
				out = append(out, Event{Key: key, Firing: true, Title: c.Title, Body: c.Body, Severity: "danger"})
			}
		default:
			st.activeSince = time.Time{}
			if st.firing {
				st.firing = false
				if st.lastRecovery.IsZero() || now.Sub(st.lastRecovery) >= Cooldown {
					st.lastRecovery = now
					out = append(out, Event{Key: key, Firing: false, Title: c.Title, Body: fmt.Sprintf("Back to normal: %s", c.Title), Severity: "success"})
				}
			}
		}
	}
	return out
}

// Firing returns the active rules and the latest start time among them, in milliseconds.
func (e *Engine) Firing(scope string) ([]string, int64) {
	e.mu.Lock()
	defer e.mu.Unlock()
	var out []string
	var since int64
	for k, s := range e.state {
		if s.firing && len(k) > len(scope) && k[:len(scope)+1] == scope+"|" {
			out = append(out, k[len(scope)+1:])
			since = max(since, s.activeSince.UnixMilli())
		}
	}
	return out, since
}

// HostConditions evaluates the host rules against the latest sample, history and heavy data.
func HostConditions(t Thresholds, label string, s Sample, cores int, raw *Raw, unreachableStreak int) []Condition {
	t = t.WithDefaults()
	var cs []Condition
	cs = append(cs, Condition{Rule: "down", Active: unreachableStreak >= t.FailuresToDown, Title: label + " is unreachable", Body: fmt.Sprintf("%d consecutive collections failed.", unreachableStreak)})
	if unreachableStreak > 0 {
		return cs // other metrics are stale while the host is down
	}
	if s.HasDisk {
		cs = append(cs, Condition{Rule: "disk", Active: s.DiskPct > t.DiskPct, Title: label + ": disk almost full", Body: fmt.Sprintf("Disk usage is %.0f%% (limit %.0f%%).", s.DiskPct, t.DiskPct)})
	}
	cs = append(cs, Condition{Rule: "mem", Active: s.MemPct > t.MemPct, For: time.Duration(t.MemForSec) * time.Second, Title: label + ": memory high", Body: fmt.Sprintf("Memory usage is %.0f%% (limit %.0f%%).", s.MemPct, t.MemPct)})
	if cores > 0 {
		cs = append(cs, Condition{Rule: "load", Active: s.Load1 > t.LoadFactor*float64(cores), For: time.Duration(t.LoadForSec) * time.Second, Title: label + ": load high", Body: fmt.Sprintf("Load %.2f on %d cores (limit %.1f×).", s.Load1, cores, t.LoadFactor)})
	}
	if raw != nil && raw.Heavy {
		running := map[string]bool{}
		for _, sv := range raw.Services {
			running[sv.Name] = sv.Active == "active" && sv.Sub == "running"
			running[trimService(sv.Name)] = running[sv.Name]
		}
		for _, c := range raw.Docker {
			running[c.Name] = c.State == "running" && c.Health != "unhealthy"
		}
		for _, name := range t.Important {
			cs = append(cs, Condition{Rule: "important:" + name, Active: !running[name], Title: label + ": " + name + " is not running", Body: name + " is marked important and is not running."})
		}
	}
	return cs
}

func trimService(n string) string {
	if len(n) > 8 && n[len(n)-8:] == ".service" {
		return n[:len(n)-8]
	}
	return n
}

// SSLCondition returns the certificate-expiry rule for a domain.
func SSLCondition(scope, domain string, days, limit int) Condition {
	return Condition{Rule: "ssl:" + domain, Active: days < limit, Title: fmt.Sprintf("%s: certificate expires in %d days", domain, max(days, 0)), Body: fmt.Sprintf("The TLS certificate for %s expires in %d days.", domain, max(days, 0))}
}
