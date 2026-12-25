package server

import (
	"context"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/monitor"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

// runbookTTL bounds how long an authorised run may keep using the HTTP check helper.
const runbookTTL = 2 * time.Hour

type runbookRuns struct {
	mu   sync.Mutex
	open map[string]time.Time // run id -> expiry
}

func (r *runbookRuns) start(now time.Time) string {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.open == nil {
		r.open = map[string]time.Time{}
	}
	for id, exp := range r.open { // prune
		if now.After(exp) {
			delete(r.open, id)
		}
	}
	id := uuid.NewString()
	r.open[id] = now.Add(runbookTTL)
	return id
}

func (r *runbookRuns) valid(id string, now time.Time) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	exp, ok := r.open[id]
	return ok && now.Before(exp)
}

func (r *runbookRuns) finish(id string) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	_, ok := r.open[id]
	delete(r.open, id)
	return ok
}

// StartRunbook records the start in the audit log and opens a run (step-up enforced by the gate: RUN-03).
func (f *Features) StartRunbook(ctx context.Context, req api.StartRunbookRequestObject) (api.StartRunbookResponseObject, error) {
	name := strings.TrimSpace(req.Body.Name)
	if name == "" {
		return nil, problem.ErrBadRequest
	}
	id := f.runs.start(f.clock())
	f.record(ctx, "runbook.start", "success", map[string]string{"name": name, "steps": strconv.Itoa(req.Body.Steps), "run": id})
	return api.StartRunbook200JSONResponse{Id: id}, nil
}

// FinishRunbook closes a run and records its outcome (RUN-05).
func (f *Features) FinishRunbook(ctx context.Context, req api.FinishRunbookRequestObject) (api.FinishRunbookResponseObject, error) {
	if !f.runs.finish(req.Id) {
		return nil, problem.ErrNotFound
	}
	d := map[string]string{"run": req.Id, "outcome": string(req.Body.Outcome)}
	if req.Body.FailedStep != nil {
		d["failedStep"] = strconv.Itoa(*req.Body.FailedStep)
	}
	outcome := "success"
	if req.Body.Outcome != "success" {
		outcome = "failure"
	}
	f.record(ctx, "runbook.finish", outcome, d)
	return api.FinishRunbook204Response{}, nil
}

// RunbookHttpCheck performs one public HTTP check for a running runbook. No redirects to private hosts, no custom headers.
func (f *Features) RunbookHttpCheck(ctx context.Context, req api.RunbookHttpCheckRequestObject) (api.RunbookHttpCheckResponseObject, error) {
	if !f.runs.valid(req.Id, f.clock()) {
		return nil, problem.ErrNotFound
	}
	c := monitor.UptimeConfig{Name: "runbook", URL: req.Body.Url, Method: "GET", IntervalMin: 5, TimeoutSec: 10, Enabled: true}
	if req.Body.ExpectStatus != nil {
		c.ExpectStatus = *req.Body.ExpectStatus
	}
	if req.Body.Keyword != nil && *req.Body.Keyword != "" {
		c.Keyword, c.KeywordMode = *req.Body.Keyword, "present"
	}
	if err := monitor.ValidateUptime(&c); err != nil {
		return nil, problem.ErrBadRequest
	}
	r := monitor.RunCheck(ctx, c, f.Up != nil && f.Up.AllowLoopback, nil)
	return api.RunbookHttpCheck200JSONResponse(toMap(r)), nil
}
