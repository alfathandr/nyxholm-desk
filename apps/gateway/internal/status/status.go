// Package status aggregates component health for Settings → System status (blueprint §11.4).
// Checks run in parallel with a short timeout and never expose provider error text.
package status

import (
	"context"
	"sort"
	"sync"
	"time"
)

// State values (match the OpenAPI enum).
const (
	OK           = "ok"
	Degraded     = "degraded"
	Down         = "down"
	Unconfigured = "unconfigured"
)

// Component is one row of the status page.
type Component struct {
	ID        string
	Status    string
	Detail    string // short, generic, non-sensitive
	CheckedAt time.Time
}

// Check inspects one component.
type Check struct {
	ID  string
	Run func(ctx context.Context) (state, detail string)
}

// Service runs checks.
type Service struct {
	Version string
	Build   string
	Timeout time.Duration
	checks  []Check
	now     func() time.Time
}

// New returns a Service with a 3 second per-check timeout.
func New(version, build string, checks ...Check) *Service {
	return &Service{Version: version, Build: build, Timeout: 3 * time.Second, checks: checks, now: time.Now}
}

// Add registers a check after construction (components that depend on services built later).
func (s *Service) Add(c Check) { s.checks = append(s.checks, c) }

// Run executes every check concurrently and returns components sorted by id.
func (s *Service) Run(ctx context.Context) []Component {
	out := make([]Component, len(s.checks))
	var wg sync.WaitGroup
	for i, c := range s.checks {
		wg.Add(1)
		go func(i int, c Check) {
			defer wg.Done()
			cctx, cancel := context.WithTimeout(ctx, s.Timeout)
			defer cancel()
			done := make(chan Component, 1)
			go func() {
				defer func() {
					if recover() != nil {
						done <- Component{ID: c.ID, Status: Down, Detail: "check failed"}
					}
				}()
				st, d := c.Run(cctx)
				done <- Component{ID: c.ID, Status: st, Detail: d}
			}()
			var comp Component
			select {
			case comp = <-done:
			case <-cctx.Done():
				comp = Component{ID: c.ID, Status: Down, Detail: "timed out"}
			}
			comp.CheckedAt = s.now().UTC()
			out[i] = comp
		}(i, c)
	}
	wg.Wait()
	sort.Slice(out, func(i, j int) bool { return out[i].ID < out[j].ID })
	return out
}
