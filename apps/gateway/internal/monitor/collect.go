package monitor

import (
	"bufio"
	"strconv"
	"strings"
	"time"
)

// CPUTimes are cumulative jiffies for one cpu line.
type CPUTimes struct{ Idle, Total uint64 }

// NetCounters are cumulative bytes per interface.
type NetCounters struct{ RX, TX uint64 }

// Raw is the parsed output of one collection (light and/or heavy).
type Raw struct {
	At       time.Time
	Hostname string
	Kernel   string
	OS       string
	Uptime   float64
	Cores    int
	CPUModel string
	CPU      map[string]CPUTimes // "cpu", "cpu0", ...
	Load     [3]float64
	Mem      Mem
	Net      map[string]NetCounters
	Disks    []Disk
	DiskIO   map[string][2]uint64 // device -> sectors read, written
	TempC    float64
	Procs    []Proc
	ProcsMem []Proc
	TCP      int
	Listen   []Listener
	Services []Unit
	Docker   []Container
	Security Security
	Heavy    bool
}

// Mem is in bytes.
type Mem struct{ Total, Free, Available, Buffers, Cached, SwapTotal, SwapFree uint64 }

// Disk is one mount.
type Disk struct {
	Device, Mount string
	Total, Used   uint64
	InodesPct     float64
}

// Proc is a process row.
type Proc struct {
	PID        int
	User, Name string
	CPU, Mem   float64
}

// Listener is a listening port.
type Listener struct{ Addr, Process string }

// Unit is a systemd service unit.
type Unit struct {
	Name, Active, Sub, Description string
	Enabled                        string
}

// Container is a Docker container.
type Container struct {
	ID, Name, Image, State, Status, Ports string
	Health                                string
	CPU                                   float64
	MemUsage                              string
	Restarts                              int
}

// Security summarises hygiene signals.
type Security struct {
	FailedLogins24h int
	RebootRequired  bool
	Updates         int
	SecurityUpdates int
}

func sections(out string) map[string][]string {
	m := map[string][]string{}
	cur := ""
	sc := bufio.NewScanner(strings.NewReader(out))
	sc.Buffer(make([]byte, 64<<10), 4<<20)
	for sc.Scan() {
		l := sc.Text()
		if strings.HasPrefix(l, "##") {
			cur = l[2:]
			continue
		}
		if cur != "" && strings.TrimSpace(l) != "" {
			m[cur] = append(m[cur], l)
		}
	}
	return m
}

func kv(lines []string) map[string]string {
	out := map[string]string{}
	for _, l := range lines {
		if k, v, ok := strings.Cut(l, "="); ok {
			out[k] = v
		}
	}
	return out
}

func u64(s string) uint64 { n, _ := strconv.ParseUint(strings.TrimSpace(s), 10, 64); return n }
func atoi(s string) int {
	n, _ := strconv.Atoi(strings.TrimSpace(s))
	return max(n, 0)
}

func f64(s string) float64 {
	f, _ := strconv.ParseFloat(strings.TrimSuffix(strings.TrimSpace(s), "%"), 64)
	return f
}

// Parse turns script output into Raw. Unknown or malformed lines are skipped; a section that is absent just
// leaves its fields empty (hosts differ: no docker, no systemd).
func Parse(out string, at time.Time) Raw {
	s := sections(out)
	r := Raw{At: at, CPU: map[string]CPUTimes{}, Net: map[string]NetCounters{}, DiskIO: map[string][2]uint64{}}
	if sys := kv(s["sys"]); len(sys) > 0 {
		r.Hostname, r.Kernel = sys["hostname"], sys["kernel"]
		r.Uptime = f64(sys["uptime"])
	}
	for _, l := range s["cpu"] {
		f := strings.Fields(l)
		if len(f) < 5 || !strings.HasPrefix(f[0], "cpu") {
			continue
		}
		var total, idle uint64
		for i, v := range f[1:] {
			n := u64(v)
			if i < 8 { // user nice system idle iowait irq softirq steal (guest is already in user)
				total += n
			}
			if i == 3 || i == 4 {
				idle += n
			}
		}
		r.CPU[f[0]] = CPUTimes{Idle: idle, Total: total}
	}
	if l := s["load"]; len(l) > 0 {
		f := strings.Fields(l[0])
		for i := 0; i < 3 && i < len(f); i++ {
			r.Load[i] = f64(f[i])
		}
	}
	for _, l := range s["mem"] {
		k, v, ok := strings.Cut(l, ":")
		if !ok {
			continue
		}
		kb := u64(strings.Fields(v + " ")[0]) * 1024
		switch k {
		case "MemTotal":
			r.Mem.Total = kb
		case "MemFree":
			r.Mem.Free = kb
		case "MemAvailable":
			r.Mem.Available = kb
		case "Buffers":
			r.Mem.Buffers = kb
		case "Cached":
			r.Mem.Cached = kb
		case "SwapTotal":
			r.Mem.SwapTotal = kb
		case "SwapFree":
			r.Mem.SwapFree = kb
		}
	}
	for _, l := range s["net"] {
		name, rest, ok := strings.Cut(l, ":")
		f := strings.Fields(rest)
		name = strings.TrimSpace(name)
		if !ok || len(f) < 9 || name == "lo" {
			continue
		}
		r.Net[name] = NetCounters{RX: u64(f[0]), TX: u64(f[8])}
	}
	if o := kv(s["os"]); len(o) > 0 {
		r.Heavy = true
		r.OS, r.CPUModel = o["os"], o["cpumodel"]
		r.Cores = atoi(o["cores"])
	}
	inodes := map[string]float64{}
	for _, l := range s["inode"] {
		f := strings.Fields(l)
		if len(f) >= 6 {
			inodes[f[5]] = f64(f[4])
		}
	}
	for _, l := range s["disk"] {
		f := strings.Fields(l)
		if len(f) < 6 {
			continue
		}
		r.Heavy = true
		r.Disks = append(r.Disks, Disk{Device: f[0], Total: u64(f[1]), Used: u64(f[2]), Mount: f[5], InodesPct: inodes[f[5]]})
	}
	for _, l := range s["diskio"] {
		f := strings.Fields(l)
		if len(f) >= 10 && !strings.HasPrefix(f[2], "loop") && !strings.HasPrefix(f[2], "ram") {
			r.DiskIO[f[2]] = [2]uint64{u64(f[5]), u64(f[9])}
		}
	}
	for _, l := range s["temp"] {
		if t := f64(l); t > 1000 {
			r.TempC = max(r.TempC, t/1000)
		}
	}
	r.Procs, r.ProcsMem = parseProcs(s["procs"]), parseProcs(s["procsmem"])
	if t := s["tcp"]; len(t) > 0 {
		r.TCP = atoi(t[0])
	}
	for _, l := range s["listen"] {
		f := strings.Fields(l)
		if len(f) >= 4 {
			p := ""
			if len(f) >= 6 {
				p = f[5]
			}
			r.Listen = append(r.Listen, Listener{Addr: f[3], Process: p})
		}
	}
	enabled := map[string]string{}
	for _, l := range s["enabled"] {
		if f := strings.Fields(l); len(f) >= 2 {
			enabled[f[0]] = f[1]
		}
	}
	for _, l := range s["services"] {
		f := strings.Fields(l)
		if len(f) < 4 || !strings.HasSuffix(f[0], ".service") {
			continue
		}
		r.Heavy = true
		r.Services = append(r.Services, Unit{Name: f[0], Active: f[2], Sub: f[3], Description: strings.Join(f[4:], " "), Enabled: enabled[f[0]]})
	}
	stats := map[string][2]string{}
	for _, l := range s["dockerstats"] {
		f := strings.Split(l, "|")
		if len(f) >= 3 {
			stats[f[0]] = [2]string{f[1], f[2]}
		}
	}
	for _, l := range s["docker"] {
		f := strings.Split(l, "|")
		if len(f) < 6 {
			continue
		}
		c := Container{ID: f[0], Name: f[1], Image: f[2], State: f[3], Status: f[4], Ports: f[5]}
		if st, ok := stats[c.ID[:min(12, len(c.ID))]]; ok {
			c.CPU, c.MemUsage = f64(st[0]), st[1]
		}
		c.Health = healthFromStatus(c.Status)
		r.Docker = append(r.Docker, c)
	}
	if sec := kv(s["security"]); len(sec) > 0 {
		r.Security = Security{FailedLogins24h: atoi(sec["failed"]), RebootRequired: sec["reboot"] == "1", Updates: atoi(sec["updates"]), SecurityUpdates: atoi(sec["secupdates"])}
	}
	return r
}

func healthFromStatus(st string) string {
	switch {
	case strings.Contains(st, "(unhealthy)"):
		return "unhealthy"
	case strings.Contains(st, "(healthy)"):
		return "healthy"
	case strings.Contains(st, "(health: starting)"):
		return "starting"
	}
	return ""
}

func parseProcs(lines []string) []Proc {
	var out []Proc
	for _, l := range lines {
		f := strings.Fields(l)
		if len(f) >= 5 {
			out = append(out, Proc{PID: atoi(f[0]), User: f[1], Name: f[2], CPU: f64(f[3]), Mem: f64(f[4])})
		}
	}
	return out
}
