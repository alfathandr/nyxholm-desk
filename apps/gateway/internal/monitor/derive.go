package monitor

import (
	"sort"
	"strings"
	"time"
)

// Sample is one stored data point (rates are per second).
type Sample struct {
	TS       int64     `json:"ts"`
	CPU      float64   `json:"cpu"`
	PerCore  []float64 `json:"cores,omitempty"`
	Load1    float64   `json:"load1"`
	Load5    float64   `json:"load5"`
	Load15   float64   `json:"load15"`
	MemPct   float64   `json:"mem"`
	MemUsed  uint64    `json:"memUsed"`
	SwapPct  float64   `json:"swap"`
	RX       float64   `json:"rx"`
	TX       float64   `json:"tx"`
	DiskPct  float64   `json:"disk"`
	IORead   float64   `json:"ioR"`
	IOWrite  float64   `json:"ioW"`
	TCP      int       `json:"tcp"`
	TempC    float64   `json:"temp,omitempty"`
	Uptime   float64   `json:"up"`
	HasDisk  bool      `json:"-"`
	HasCores bool      `json:"-"`
}

func pctUsed(total, avail uint64) float64 {
	if total == 0 {
		return 0
	}
	return 100 * float64(total-min(avail, total)) / float64(total)
}

// Derive computes a Sample from the current collection and the previous one (for rates). prev may be nil.
func Derive(prev, cur *Raw) Sample {
	s := Sample{TS: cur.At.Unix(), Load1: cur.Load[0], Load5: cur.Load[1], Load15: cur.Load[2], TCP: cur.TCP, TempC: cur.TempC, Uptime: cur.Uptime}
	avail := cur.Mem.Available
	if avail == 0 {
		avail = cur.Mem.Free + cur.Mem.Buffers + cur.Mem.Cached
	}
	s.MemPct = pctUsed(cur.Mem.Total, avail)
	s.MemUsed = cur.Mem.Total - min(avail, cur.Mem.Total)
	s.SwapPct = pctUsed(cur.Mem.SwapTotal, cur.Mem.SwapFree)
	for _, d := range cur.Disks {
		if d.Total > 0 {
			if p := 100 * float64(d.Used) / float64(d.Total); p > s.DiskPct {
				s.DiskPct = p
			}
			s.HasDisk = true
		}
	}
	if prev == nil {
		return s
	}
	dt := cur.At.Sub(prev.At).Seconds()
	if dt <= 0 {
		return s
	}
	pct := func(a, b CPUTimes) (float64, bool) {
		dTotal := float64(b.Total) - float64(a.Total)
		if dTotal <= 0 {
			return 0, false
		}
		return 100 * (1 - (float64(b.Idle)-float64(a.Idle))/dTotal), true
	}
	if a, ok := prev.CPU["cpu"]; ok {
		if v, ok := pct(a, cur.CPU["cpu"]); ok {
			s.CPU = clampPct(v)
		}
	}
	var names []string
	for n := range cur.CPU {
		if n != "cpu" {
			names = append(names, n)
		}
	}
	sort.Slice(names, func(i, j int) bool {
		return len(names[i]) < len(names[j]) || (len(names[i]) == len(names[j]) && names[i] < names[j])
	})
	for _, n := range names {
		v, _ := pct(prev.CPU[n], cur.CPU[n])
		s.PerCore = append(s.PerCore, clampPct(v))
		s.HasCores = true
	}
	var rx, tx float64
	for n, c := range cur.Net {
		if p, ok := prev.Net[n]; ok && c.RX >= p.RX && c.TX >= p.TX { // counters reset on reboot
			rx += float64(c.RX - p.RX)
			tx += float64(c.TX - p.TX)
		}
	}
	s.RX, s.TX = rx/dt, tx/dt
	if len(cur.DiskIO) > 0 && len(prev.DiskIO) > 0 {
		var rd, wr float64
		for dev, c := range cur.DiskIO {
			if p, ok := prev.DiskIO[dev]; ok && !isPartition(dev) && c[0] >= p[0] && c[1] >= p[1] {
				rd += float64(c[0]-p[0]) * 512
				wr += float64(c[1]-p[1]) * 512
			}
		}
		s.IORead, s.IOWrite = rd/dt, wr/dt
	}
	return s
}

func clampPct(v float64) float64 { return max(0, min(100, v)) }

// isPartition reports names like sda1 / nvme0n1p1 so I/O is not double counted with the parent device.
func isPartition(dev string) bool {
	if strings.HasPrefix(dev, "nvme") || strings.HasPrefix(dev, "mmcblk") {
		i := strings.LastIndex(dev, "p")
		return i > 0 && i < len(dev)-1 && dev[i-1] >= '0' && dev[i-1] <= '9'
	}
	if strings.HasPrefix(dev, "sd") || strings.HasPrefix(dev, "vd") || strings.HasPrefix(dev, "xvd") || strings.HasPrefix(dev, "hd") {
		last := dev[len(dev)-1]
		return last >= '0' && last <= '9'
	}
	return false
}

// Bucket averages samples into fixed windows (rollups: 5 min and 1 hour).
func Bucket(samples []Sample, size time.Duration) []Sample {
	if len(samples) == 0 {
		return nil
	}
	step := int64(size.Seconds())
	var out []Sample
	var acc Sample
	n := 0
	cur := samples[0].TS / step
	flush := func() {
		if n == 0 {
			return
		}
		f := float64(n)
		acc.TS = cur * step
		acc.CPU /= f
		acc.Load1 /= f
		acc.Load5 /= f
		acc.Load15 /= f
		acc.MemPct /= f
		acc.SwapPct /= f
		acc.RX /= f
		acc.TX /= f
		acc.IORead /= f
		acc.IOWrite /= f
		acc.DiskPct /= f
		acc.MemUsed /= uint64(n) // #nosec G115 -- n is the bucket's sample count, always > 0 and small
		acc.TCP /= n
		out = append(out, acc)
		acc, n = Sample{}, 0
	}
	for _, s := range samples {
		b := s.TS / step
		if b != cur {
			flush()
			cur = b
		}
		acc.CPU += s.CPU
		acc.Load1 += s.Load1
		acc.Load5 += s.Load5
		acc.Load15 += s.Load15
		acc.MemPct += s.MemPct
		acc.SwapPct += s.SwapPct
		acc.RX += s.RX
		acc.TX += s.TX
		acc.IORead += s.IORead
		acc.IOWrite += s.IOWrite
		acc.DiskPct += s.DiskPct
		acc.MemUsed += s.MemUsed
		acc.TCP += s.TCP
		acc.Uptime = s.Uptime
		n++
	}
	flush()
	return out
}
