package monitor

import (
	"os/exec"
	"runtime"
	"strings"
	"testing"
	"time"
)

const lightOut = `##sys
hostname=web-1
kernel=Linux 6.1.0
uptime=1234.56
##cpu
cpu  100 0 100 800 0 0 0 0 0 0
cpu0 50 0 50 400 0 0 0 0 0 0
cpu1 50 0 50 400 0 0 0 0 0 0
##load
0.50 0.40 0.30 1/200 999
##mem
MemTotal:        2048000 kB
MemFree:          100000 kB
MemAvailable:    1024000 kB
Buffers:           10000 kB
Cached:           200000 kB
SwapTotal:       1000000 kB
SwapFree:         500000 kB
##net
    lo: 100 1 0 0 0 0 0 0 100 1 0 0 0 0 0 0
  eth0: 1000 10 0 0 0 0 0 0 2000 20 0 0 0 0 0 0
`

func TestParseLightAndDeriveRates(t *testing.T) {
	t0 := time.Unix(1_700_000_000, 0)
	a := Parse(lightOut, t0)
	if a.Hostname != "web-1" || a.Load[0] != 0.5 || a.Mem.Total != 2048000*1024 || len(a.Net) != 1 || a.CPU["cpu"].Total != 1000 {
		t.Fatalf("parse: %+v", a)
	}
	next := strings.NewReplacer("cpu  100 0 100 800", "cpu  200 0 200 1000", "cpu0 50 0 50 400", "cpu0 100 0 100 500", "cpu1 50 0 50 400", "cpu1 100 0 100 500", "eth0: 1000", "eth0: 31000", "0 0 0 0 0 0 2000", "0 0 0 0 0 0 62000").Replace(lightOut)
	b := Parse(next, t0.Add(30*time.Second))
	s := Derive(&a, &b)
	if s.CPU < 49.9 || s.CPU > 50.1 {
		t.Fatalf("cpu %.1f", s.CPU)
	}
	if len(s.PerCore) != 2 || s.RX != 1000 || s.TX != 2000 {
		t.Fatalf("rates: %+v", s)
	}
	if s.MemPct < 49 || s.MemPct > 51 || s.SwapPct != 50 {
		t.Fatalf("mem %.1f swap %.1f", s.MemPct, s.SwapPct)
	}
	if first := Derive(nil, &a); first.CPU != 0 {
		t.Fatal("no rates without a previous sample")
	}
}

func TestDeriveSurvivesCounterReset(t *testing.T) {
	t0 := time.Unix(1_700_000_000, 0)
	a := Parse(lightOut, t0)
	b := Parse(strings.Replace(lightOut, "eth0: 1000", "eth0: 5", 1), t0.Add(30*time.Second))
	if s := Derive(&a, &b); s.RX != 0 {
		t.Fatalf("reboot must not produce negative or huge rates: %+v", s)
	}
}

func TestParseHeavy(t *testing.T) {
	out := `##os
os=Debian GNU/Linux 12
cores=4
cpumodel=Fake CPU
##disk
/dev/vda1 100000000000 90000000000 10000000000 90% /
/dev/vdb1 50000000000 1000000000 49000000000 2% /data
##inode
/dev/vda1 1000 500 500 50% /
##procs
  1 root systemd 0.5 0.1
##tcp
12
##listen
LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=1,fd=3))
##services
ssh.service loaded active running OpenBSD Secure Shell server
nginx.service loaded failed failed A high performance web server
##enabled
ssh.service enabled
nginx.service disabled
##docker
abcdef1234567890|web|nginx:1|running|Up 2 hours (unhealthy)|0.0.0.0:80->80/tcp
##dockerstats
abcdef123456|1.5%|10MiB / 1GiB
##security
failed=7
reboot=1
updates=5
secupdates=2
`
	r := Parse(out, time.Now())
	if !r.Heavy || r.Cores != 4 || len(r.Disks) != 2 || r.Disks[0].InodesPct != 50 || r.TCP != 12 || len(r.Listen) != 1 {
		t.Fatalf("heavy: %+v", r)
	}
	if len(r.Services) != 2 || r.Services[1].Active != "failed" || r.Services[1].Enabled != "disabled" {
		t.Fatalf("services: %+v", r.Services)
	}
	if len(r.Docker) != 1 || r.Docker[0].Health != "unhealthy" || r.Docker[0].CPU != 1.5 {
		t.Fatalf("docker: %+v", r.Docker)
	}
	if r.Security != (Security{7, true, 5, 2}) {
		t.Fatalf("security: %+v", r.Security)
	}
	s := Derive(nil, &r)
	if s.DiskPct != 90 {
		t.Fatalf("disk %.0f", s.DiskPct)
	}
}

// The real scripts must work on this machine (a Linux CI runner) and produce usable numbers.
func TestScriptsRunLocally(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("linux only")
	}
	run := func(script string) Raw {
		out, err := exec.Command("sh", "-c", script).Output() // #nosec G204 -- fixed constant scripts
		if err != nil && len(out) == 0 {
			t.Fatal(err)
		}
		return Parse(string(out), time.Now())
	}
	a := run(LightScript)
	time.Sleep(300 * time.Millisecond)
	b := run(LightScript)
	if a.Hostname == "" || a.Mem.Total == 0 || len(a.CPU) < 2 {
		t.Fatalf("light: %+v", a)
	}
	s := Derive(&a, &b)
	if s.CPU < 0 || s.CPU > 100 || s.MemPct <= 0 || s.MemPct > 100 {
		t.Fatalf("sample: %+v", s)
	}
	h := run(HeavyScript)
	if !h.Heavy || h.Cores == 0 || len(h.Disks) == 0 {
		t.Fatalf("heavy: cores=%d disks=%d", h.Cores, len(h.Disks))
	}
}

func TestEngineForDurationCooldownAndRecovery(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	firstStart := now.UnixMilli()
	e := NewEngine(func() time.Time { return now })
	cond := func(active bool) []Condition {
		return []Condition{{Rule: "mem", Active: active, For: 5 * time.Minute, Title: "mem high", Body: "b"}}
	}
	if ev := e.Eval("h", cond(true)); len(ev) != 0 {
		t.Fatal("must wait out the for-duration")
	}
	now = now.Add(4 * time.Minute)
	if ev := e.Eval("h", cond(true)); len(ev) != 0 {
		t.Fatal("still waiting")
	}
	now = now.Add(2 * time.Minute)
	ev := e.Eval("h", cond(true))
	if len(ev) != 1 || !ev[0].Firing {
		t.Fatalf("should fire: %+v", ev)
	}
	now = now.Add(12 * time.Hour)
	if ev := e.Eval("h", cond(true)); len(ev) != 0 {
		t.Fatal("daily cooldown suppresses repeats within 24h")
	}
	now = now.Add(12*time.Hour + time.Minute)
	if ev := e.Eval("h", cond(true)); len(ev) != 1 {
		t.Fatal("repeat after 24h cooldown")
	}
	if got, since := e.Firing("h"); len(got) != 1 || got[0] != "mem" || since != firstStart {
		t.Fatalf("firing: %v, started at %d", got, since)
	}
	ev = e.Eval("h", cond(false))
	if len(ev) != 1 || ev[0].Firing {
		t.Fatalf("recovery notification: %+v", ev)
	}
	if ev := e.Eval("h", cond(false)); len(ev) != 0 {
		t.Fatal("recovery only once")
	}
	// A blip shorter than the duration never fires.
	e.Eval("h", cond(true))
	now = now.Add(time.Minute)
	e.Eval("h", cond(false))
	now = now.Add(10 * time.Minute)
	if ev := e.Eval("h", cond(true)); len(ev) != 0 {
		t.Fatal("timer must restart after the condition clears")
	}
	secondStart := now.UnixMilli()
	now = now.Add(5 * time.Minute)
	if ev := e.Eval("h", cond(true)); len(ev) != 0 {
		t.Fatalf("flapping within 24h must not spam duplicate notifications: %+v", ev)
	}
	if _, since := e.Firing("h"); since != secondStart {
		t.Fatalf("recurrent alert started at %d, want %d", since, secondStart)
	}
}

func TestHostConditions(t *testing.T) {
	th := Thresholds{Important: []string{"nginx", "web"}}
	raw := Parse(`##os
os=x
cores=2
##services
nginx.service loaded failed failed Web
##docker
abc|web|img|running|Up|`+"\n", time.Now())
	s := Sample{DiskPct: 95, HasDisk: true, MemPct: 10, Load1: 5}
	get := func(cs []Condition, rule string) Condition {
		for _, c := range cs {
			if c.Rule == rule {
				return c
			}
		}
		t.Fatalf("no rule %s in %+v", rule, cs)
		return Condition{}
	}
	cs := HostConditions(th, "web-1", s, 2, &raw, 0)
	if !get(cs, "disk").Active || get(cs, "mem").Active || !get(cs, "load").Active {
		t.Fatalf("thresholds: %+v", cs)
	}
	if !get(cs, "important:nginx").Active || get(cs, "important:web").Active {
		t.Fatal("important services/containers")
	}
	down := HostConditions(th, "web-1", s, 2, &raw, 3)
	if !get(down, "down").Active || len(down) != 1 {
		t.Fatalf("unreachable hides stale metric rules: %+v", down)
	}
	if HostConditions(th, "x", s, 2, &raw, 2)[0].Active {
		t.Fatal("two failures are not enough (needs 3)")
	}
	if !SSLCondition("h", "a.com", 10, 14).Active || SSLCondition("h", "a.com", 30, 14).Active {
		t.Fatal("ssl")
	}
}

func TestBucketAveragesAndIsPartition(t *testing.T) {
	var in []Sample
	for i := 0; i < 20; i++ {
		in = append(in, Sample{TS: 1_700_000_100 + int64(i*30), CPU: float64(i % 2 * 100), MemUsed: 100, TCP: 4})
	}
	out := Bucket(in, 5*time.Minute)
	if len(out) < 2 || out[0].CPU < 40 || out[0].CPU > 60 || out[0].MemUsed != 100 {
		t.Fatalf("bucket: %+v", out)
	}
	for dev, want := range map[string]bool{"sda": false, "sda1": true, "nvme0n1": false, "nvme0n1p1": true, "vda": false, "mmcblk0p2": true, "dm-0": false} {
		if isPartition(dev) != want {
			t.Errorf("%s: want %v", dev, want)
		}
	}
}
