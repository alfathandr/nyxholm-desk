package tradingx

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strings"
	"sync"
	"time"
)

// Model status values persisted in trading_ai_model_status.
const (
	ModelStatusReady       = "READY"
	ModelStatusQuotaPaused = "QUOTA_PAUSED"
	ModelStatusUnavailable = "UNAVAILABLE"
)

// Router failure reasons (attempt classification).
const (
	RouterReasonQuota       = "quota"
	RouterReasonUnavailable = "unavailable"
	RouterReasonDeprecated  = "deprecated"
	RouterReasonTimeout     = "timeout"
	RouterReasonError       = "error"
	RouterReasonPaused      = "paused"
)

// Error kinds: what went wrong, independent of the pause reason. They drive the UI badge so a
// quota limit is not confused with a configuration or network problem.
const (
	ErrKindQuota       = "quota"
	ErrKindConfig      = "config"
	ErrKindNetwork     = "network"
	ErrKindTimeout     = "timeout"
	ErrKindUnavailable = "unavailable"
	ErrKindError       = "error"
)

// Health values shown by the UI badge.
const (
	HealthUnknown = "unknown" // never called
	HealthOK      = "ok"
	HealthFailed  = "failed"
	HealthLimit   = "limit"
	HealthPaused  = "paused"
)

// Attempt outcomes reported to callers.
const (
	AttemptOK      = "ok"
	AttemptFailed  = "failed"
	AttemptSkipped = "skipped"
)

// RouterPauseDuration is how long a model stays paused after a quota or availability failure.
const RouterPauseDuration = 30 * time.Minute

const routerEventCapacity = 100

var (
	// ErrAllModelsFailed is returned when every model in a role's chain failed; callers must hold
	// state (no new positions).
	ErrAllModelsFailed = errors.New("tradingx: all ai router models failed")
	// ErrUnknownRouterRole indicates an unknown task role.
	ErrUnknownRouterRole = errors.New("tradingx: unknown ai router role")

	quotaReplyRe = regexp.MustCompile(`resource_exhausted|quota reached|quota exceeded|insufficient_quota`)
	quotaErrRe   = regexp.MustCompile(`(?i)\b429\b|resource[_ ]?exhausted|quota|rate[ -]?limit|too many requests|usage limit|limit (?:reached|exceeded|hit)|\b(?:5|five)[ -]?(?:hour|jam|h)\b|insufficient_quota|exhausted`)
	configErrRe  = regexp.MustCompile(`(?i)api key|unauthori[sz]ed|forbidden|not logged in|log ?in required|credential|not configured|no hermes profile|trading module|profile not found|profile settings|\b40[134]\b|provider[^.\n]{0,60}(?:not found|unknown|not registered|not available)|no provider|authentication`)
	networkErrRe = regexp.MustCompile(`(?i)agent unavailable|connection (?:refused|reset|closed)|\beof\b|no such host|dial tcp|tls|\b50[234]\b|upstream is unavailable|bad gateway|service unavailable|network`)
	unavailErrRe = regexp.MustCompile(`(?i)model[^.\n]{0,80}(?:not found|not available|unavailable|deprecated|does not exist|not supported|no longer|retired|unknown|decommissioned)|(?:unknown|invalid|unsupported|deprecated|retired) model|no such model|model_not_found`)
)

// IsQuotaReply reports a quota notice delivered as content: short, no JSON, explicit wording.
// quotaErrRe is deliberately not used: it matches words that occur in market analysis.
func IsQuotaReply(content string) bool {
	return isQuotaReply(content)
}

func isQuotaReply(content string) bool {
	text := strings.ToLower(strings.TrimSpace(content))
	return len(text) < 600 && !strings.Contains(text, "{") && quotaReplyRe.MatchString(text)
}

// AIRuntimeError lets runtimes report an upstream HTTP status alongside the message.
type AIRuntimeError struct {
	Status  int
	Message string
}

func (e *AIRuntimeError) Error() string {
	if e.Status > 0 {
		return fmt.Sprintf("HTTP %d: %s", e.Status, e.Message)
	}
	return e.Message
}

// AIRouterCall is one model attempt handed to the runtime.
type AIRouterCall struct {
	Role         string
	Base         AIConfig // legacy single config: Hermes profile and model
	Transport    string   // effective transport: "hermes"
	Model        string   // runtime model id ("" = legacy model from Base)
	Provider     string   // Hermes provider for Model ("" = the profile's own default)
	ProfileID    string   // Hermes profile serving this attempt ("" = Base.HermesProfileID)
	Effort       string   // reasoning effort ("" = runtime default)
	SystemPrompt string
	UserPayload  string
}

// AIRouterRuntimeResult is a successful runtime response.
type AIRouterRuntimeResult struct {
	Content       string
	EngineType    string
	ModelName     string
	ProviderLabel string
	Usage         json.RawMessage
	Provider      string // Hermes provider the call was sent with ("" = profile default)
	ProfileID     string // Hermes profile that served the call
	ProfileName   string
}

// AIRouterRuntime executes one attempt (Hermes OpenAI-compatible chat).
type AIRouterRuntime interface {
	Call(ctx context.Context, call AIRouterCall) (AIRouterRuntimeResult, error)
}

// AIRouterRequest is the input of Invoke.
type AIRouterRequest struct {
	Base         AIConfig
	SystemPrompt string
	UserPayload  string
	// IgnorePause makes a real call even when the model is paused (Test Call probes).
	IgnorePause bool
}

// AIRouterAttempt reports the single model attempt.
type AIRouterAttempt struct {
	Slot      string `json:"slot"` // always "primary"
	Model     string `json:"model"`
	Label     string `json:"label"`
	Effort    string `json:"effort"`
	Outcome   string `json:"outcome"` // ok | failed | skipped
	Reason    string `json:"reason,omitempty"`
	ErrorKind string `json:"errorKind,omitempty"`
	Error     string `json:"error,omitempty"`
	LatencyMs int64  `json:"latencyMs"`
	Provider  string `json:"provider,omitempty"`  // Hermes provider sent with the model
	ProfileID string `json:"profileId,omitempty"` // Hermes profile that served the attempt
}

// AIRouterResult is a successful Invoke outcome.
type AIRouterResult struct {
	AIRouterRuntimeResult
	Role         string            `json:"role"`
	Model        string            `json:"model"`
	ModelLabel   string            `json:"modelLabel"`
	Effort       string            `json:"effort"`
	Transport    string            `json:"transport"`
	FallbackUsed bool              `json:"fallbackUsed"`
	Attempts     []AIRouterAttempt `json:"attempts"`
	LatencyMs    int64             `json:"latencyMs"`
}

// AllModelsFailedError wraps ErrAllModelsFailed with the attempt trail.
type AllModelsFailedError struct {
	Role     string
	Attempts []AIRouterAttempt
}

func (e *AllModelsFailedError) Error() string {
	parts := make([]string, 0, len(e.Attempts))
	for _, a := range e.Attempts {
		if a.Outcome == AttemptFailed {
			parts = append(parts, fmt.Sprintf("%s(%s): %s", a.Model, a.Effort, a.Error))
		}
	}
	for _, a := range e.Attempts {
		if a.Outcome == AttemptSkipped {
			parts = append(parts, fmt.Sprintf("%s skipped (%s)", a.Model, a.ErrorKind))
		}
	}
	return fmt.Sprintf("%v for role %s: %s", ErrAllModelsFailed, e.Role, strings.Join(parts, "; "))
}

func (e *AllModelsFailedError) Unwrap() error { return ErrAllModelsFailed }

// AIRouterEvent is one model switch (fallback, skip or migration).
type AIRouterEvent struct {
	At         int64  `json:"at"`
	Role       string `json:"role"`
	RoleLabel  string `json:"roleLabel"`
	FromModel  string `json:"fromModel"`
	FromEffort string `json:"fromEffort"`
	ToModel    string `json:"toModel"`
	ToEffort   string `json:"toEffort"`
	Reason     string `json:"reason"`
	Message    string `json:"message"`
}

// AIRouterHook receives every model switch (e.g. the future desk_events writer).
type AIRouterHook interface {
	OnFallback(ctx context.Context, ev AIRouterEvent)
}

// AIRouterHookFunc adapts a function to AIRouterHook.
type AIRouterHookFunc func(ctx context.Context, ev AIRouterEvent)

// OnFallback implements AIRouterHook.
func (f AIRouterHookFunc) OnFallback(ctx context.Context, ev AIRouterEvent) { f(ctx, ev) }

// AIRoleCounter holds per-role counters for one model.
type AIRoleCounter struct {
	Calls     int64 `json:"calls"`
	Failures  int64 `json:"failures"`
	Fallbacks int64 `json:"fallbacks"`
}

// AIModelStatus is the persisted health/quota state of one model key.
type AIModelStatus struct {
	Model         string                   `json:"model"`
	Label         string                   `json:"label"`
	QuotaFamily   string                   `json:"quotaFamily"`
	Status        string                   `json:"status"`
	PausedUntil   int64                    `json:"pausedUntil"`
	LastError     string                   `json:"lastError"`
	LastErrorKind string                   `json:"lastErrorKind"`
	Health        string                   `json:"health"`
	LastOKAt      int64                    `json:"lastOkAt"`
	LastFailAt    int64                    `json:"lastFailAt"`
	LastLatencyMs int64                    `json:"lastLatencyMs"`
	CallsTotal    int64                    `json:"callsTotal"`
	FailuresTotal int64                    `json:"failuresTotal"`
	LastUsedAt    int64                    `json:"lastUsedAt"`
	RoleCounters  map[string]AIRoleCounter `json:"roleCounters"`
}

// AIRouter routes every task role to the single Hermes profile default model with quota pause.
type AIRouter struct {
	DB      *sql.DB
	Runtime AIRouterRuntime
	Now     func() time.Time

	mu       sync.Mutex
	loaded   bool
	statuses map[string]*AIModelStatus
	events   []AIRouterEvent
	hooks    []AIRouterHook
	memCfg   *AIRouterConfig // used when DB == nil
}

// NewAIRouter builds a router persisting to db (nil = in-memory only).
func NewAIRouter(db *sql.DB, rt AIRouterRuntime) *AIRouter {
	return &AIRouter{DB: db, Runtime: rt}
}

// AddHook registers a fallback hook.
func (r *AIRouter) AddHook(h AIRouterHook) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.hooks = append(r.hooks, h)
}

func (r *AIRouter) now() time.Time {
	if r.Now != nil {
		return r.Now()
	}
	return time.Now()
}

// Config returns the effective router config (legacy when none is stored).
func (r *AIRouter) Config(ctx context.Context) (AIRouterConfig, error) {
	if r.DB == nil {
		r.mu.Lock()
		defer r.mu.Unlock()
		if r.memCfg != nil {
			return cloneRouterConfig(*r.memCfg), nil
		}
		return LegacyRouterConfig(), nil
	}
	return LoadRouterConfig(ctx, r.DB)
}

// SaveConfig validates and stores cfg.
func (r *AIRouter) SaveConfig(ctx context.Context, cfg AIRouterConfig) (AIRouterConfig, error) {
	if r.DB == nil {
		r.mu.Lock()
		defer r.mu.Unlock()
		prev := int64(0)
		if r.memCfg != nil {
			prev = r.memCfg.Revision
		}
		cfg.Revision = prev
		saved, err := SaveRouterConfig(ctx, nil, cfg)
		if err != nil {
			return AIRouterConfig{}, err
		}
		c := cloneRouterConfig(saved)
		r.memCfg = &c
		return saved, nil
	}
	return SaveRouterConfig(ctx, r.DB, cfg)
}

// ClearConfig returns to legacy single-model routing.
func (r *AIRouter) ClearConfig(ctx context.Context) error {
	if r.DB == nil {
		r.mu.Lock()
		r.memCfg = nil
		r.mu.Unlock()
		return nil
	}
	return ClearRouterConfig(ctx, r.DB)
}

func cloneRouterConfig(c AIRouterConfig) AIRouterConfig {
	roles := make(map[string]AIRoleRoute, len(c.Roles))
	for k, v := range c.Roles {
		roles[k] = v
	}
	c.Roles = roles
	return c
}

// Events returns the recent model-switch events, newest first.
func (r *AIRouter) Events() []AIRouterEvent {
	r.mu.Lock()
	defer r.mu.Unlock()
	out := make([]AIRouterEvent, len(r.events))
	for i, ev := range r.events {
		out[len(r.events)-1-i] = ev
	}
	return out
}

// NormalizeRouterRole returns the canonical role id ("" => fast_scanner_and_guard).
func NormalizeRouterRole(role string) (string, error) {
	role = strings.ToLower(strings.TrimSpace(role))
	if role == "" {
		return RoleFastScannerAndGuard, nil
	}
	if _, ok := LookupRouterRole(role); !ok {
		return "", fmt.Errorf("%w: %q", ErrUnknownRouterRole, role)
	}
	return role, nil
}

func modelKeyLabel(key string) (label, short, family string) {
	if m, ok := LookupRouterModel(key); ok {
		return m.Label, m.ShortLabel, m.QuotaFamily
	}
	return key, key, QuotaFamilyHermes
}

// routerKey is the single status row: the selected Hermes profile's built-in default model.
const routerKey = ModelHermesDefault

// Invoke runs the single Hermes call for role with the role timeout. The model is always the
// selected Hermes profile's own default (the runtime is called with an empty model).
func (r *AIRouter) Invoke(ctx context.Context, role string, req AIRouterRequest) (AIRouterResult, error) {
	role, err := NormalizeRouterRole(role)
	if err != nil {
		return AIRouterResult{}, err
	}
	if r.Runtime == nil {
		return AIRouterResult{}, errors.New("tradingx: ai router runtime not configured")
	}
	cfg, err := r.Config(ctx)
	if err != nil {
		return AIRouterResult{}, err
	}
	rr := cfg.Roles[role]
	started := r.now()
	r.ensureLoaded(ctx)

	timeout := time.Duration(rr.TimeoutSeconds) * time.Second
	if timeout <= 0 {
		timeout = routerLegacyTimeoutSeconds * time.Second
	}
	base := AIRouterAttempt{Slot: "primary", Model: routerKey, Label: labelOf(routerKey), Effort: EffortDefault}

	// A quota-paused model is not called: the engine holds new entries until the pause ends.
	if !req.IgnorePause && r.pausedAt(started) {
		a := base
		a.Outcome, a.Reason, a.ErrorKind = AttemptSkipped, RouterReasonPaused, r.pausedKind(started)
		failed := &AllModelsFailedError{Role: role, Attempts: []AIRouterAttempt{a}}
		r.notifyAllFailed(ctx, failed)
		return AIRouterResult{}, failed
	}

	attemptCtx, cancel := context.WithTimeout(ctx, timeout)
	t0 := r.now()
	res, callErr := r.Runtime.Call(attemptCtx, AIRouterCall{
		Role: role, Base: req.Base, Transport: AIModeHermes,
		SystemPrompt: req.SystemPrompt, UserPayload: req.UserPayload,
	})
	timedOut := errors.Is(attemptCtx.Err(), context.DeadlineExceeded)
	cancel()
	if callErr == nil && isQuotaReply(res.Content) {
		// Some runtimes return the provider's quota notice as a successful reply.
		callErr = &AIRuntimeError{Status: 429, Message: truncateRunes(res.Content, 300)}
	}
	lat := r.now().Sub(t0).Milliseconds()
	if callErr == nil {
		r.recordSuccess(ctx, role, routerKey, lat)
		a := base
		a.Outcome, a.LatencyMs, a.Provider, a.ProfileID = AttemptOK, lat, res.Provider, res.ProfileID
		return AIRouterResult{
			AIRouterRuntimeResult: res,
			Role:                  role,
			Model:                 routerKey,
			ModelLabel:            labelOf(routerKey),
			Effort:                EffortDefault,
			Transport:             AIModeHermes,
			FallbackUsed:          false,
			Attempts:              []AIRouterAttempt{a},
			LatencyMs:             r.now().Sub(started).Milliseconds(),
		}, nil
	}
	if ctx.Err() != nil && !timedOut {
		return AIRouterResult{}, ctx.Err()
	}
	reason := ClassifyRouterError(callErr, timedOut)
	kind := ClassifyErrorKind(callErr, timedOut)
	errText := truncateRunes(callErr.Error(), 300)
	if timedOut {
		errText = fmt.Sprintf("timeout after %ds: %s", int(timeout/time.Second), errText)
	}
	r.recordFailure(ctx, role, routerKey, reason, kind, errText, lat)
	a := base
	a.Outcome, a.Reason, a.ErrorKind, a.Error, a.LatencyMs = AttemptFailed, reason, kind, errText, lat
	failed := &AllModelsFailedError{Role: role, Attempts: []AIRouterAttempt{a}}
	r.notifyAllFailed(ctx, failed)
	return AIRouterResult{}, failed
}

// RecordSuccess lets other Hermes consumers (Live Chat stream) report a healthy completion
// on the shared model.
func (r *AIRouter) RecordSuccess(ctx context.Context, role string, latencyMs int64) {
	r.ensureLoaded(ctx)
	r.recordSuccess(ctx, role, routerKey, latencyMs)
}

// RecordFailure lets other Hermes consumers (Live Chat stream) report an upstream failure so a
// quota limit pauses the shared model for every role.
func (r *AIRouter) RecordFailure(ctx context.Context, role string, err error) {
	if err == nil {
		return
	}
	r.ensureLoaded(ctx)
	reason := ClassifyRouterError(err, false)
	r.recordFailure(ctx, role, routerKey, reason, ClassifyErrorKind(err, false), truncateRunes(err.Error(), 300), 0)
}

// Paused reports whether the shared model is currently paused (quota or unavailable).
func (r *AIRouter) Paused(ctx context.Context) bool {
	r.ensureLoaded(ctx)
	return r.pausedAt(r.now())
}

func (r *AIRouter) pausedAt(now time.Time) bool {
	st := r.statusOf(routerKey, now)
	return st.Status != ModelStatusReady && st.PausedUntil > now.Unix()
}

func (r *AIRouter) pausedKind(now time.Time) string {
	if st := r.statusOf(routerKey, now); st.Status == ModelStatusQuotaPaused && st.PausedUntil > now.Unix() {
		return ErrKindQuota
	}
	return ErrKindUnavailable
}

// AIRouterFailHook is an optional extension of AIRouterHook: hooks implementing it are told when
// every model of a role's chain failed.
type AIRouterFailHook interface {
	OnAllFailed(ctx context.Context, err *AllModelsFailedError)
}

func (r *AIRouter) notifyAllFailed(ctx context.Context, err *AllModelsFailedError) {
	r.mu.Lock()
	hooks := append([]AIRouterHook(nil), r.hooks...)
	r.mu.Unlock()
	for _, h := range hooks {
		if fh, ok := h.(AIRouterFailHook); ok {
			fh.OnAllFailed(ctx, err)
		}
	}
}

func labelOf(key string) string {
	l, _, _ := modelKeyLabel(key)
	return l
}

func truncateRunes(s string, n int) string {
	s = strings.TrimSpace(s)
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n]) + "..."
}

// ClassifyRouterError maps a runtime error to a router reason.
func ClassifyRouterError(err error, timedOut bool) string {
	if err == nil {
		return ""
	}
	var rte *AIRuntimeError
	status := 0
	if errors.As(err, &rte) {
		status = rte.Status
	}
	msg := err.Error()
	switch {
	case status == 429 || quotaErrRe.MatchString(msg):
		return RouterReasonQuota
	case unavailErrRe.MatchString(msg):
		return RouterReasonUnavailable
	case timedOut || errors.Is(err, context.DeadlineExceeded):
		return RouterReasonTimeout
	default:
		return RouterReasonError
	}
}

// ClassifyErrorKind says what class of problem an error is: quota, config (credentials, provider
// or profile), network (agent unreachable), timeout, unavailable model, or a plain error.
func ClassifyErrorKind(err error, timedOut bool) string {
	if err == nil {
		return ""
	}
	var rte *AIRuntimeError
	status := 0
	if errors.As(err, &rte) {
		status = rte.Status
	}
	msg := err.Error()
	switch {
	case status == 429 || quotaErrRe.MatchString(msg):
		return ErrKindQuota
	case unavailErrRe.MatchString(msg):
		return ErrKindUnavailable
	case timedOut || errors.Is(err, context.DeadlineExceeded):
		return ErrKindTimeout
	case status == 401 || status == 403 || status == 404 || configErrRe.MatchString(msg):
		return ErrKindConfig
	case status == 502 || status == 503 || status == 504 || networkErrRe.MatchString(msg):
		return ErrKindNetwork
	default:
		return ErrKindError
	}
}

// --- status bookkeeping ---

func (r *AIRouter) ensureLoaded(ctx context.Context) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.loaded {
		return
	}
	r.statuses = map[string]*AIModelStatus{}
	r.loaded = true
	if r.DB == nil {
		return
	}
	rows, err := r.DB.QueryContext(ctx, `SELECT model, status, paused_until, last_error, last_latency_ms, calls_total,
		failures_total, last_used_at, role_counters_json, last_error_kind, last_ok_at, last_fail_at FROM trading_ai_model_status`)
	if err != nil {
		r.loaded = false
		return
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var s AIModelStatus
		var counters string
		if err := rows.Scan(&s.Model, &s.Status, &s.PausedUntil, &s.LastError, &s.LastLatencyMs, &s.CallsTotal,
			&s.FailuresTotal, &s.LastUsedAt, &counters, &s.LastErrorKind, &s.LastOKAt, &s.LastFailAt); err != nil {
			continue
		}
		_ = json.Unmarshal([]byte(counters), &s.RoleCounters)
		if s.RoleCounters == nil {
			s.RoleCounters = map[string]AIRoleCounter{}
		}
		s.Label, _, s.QuotaFamily = modelKeyLabel(s.Model)
		r.statuses[s.Model] = &s
	}
}

func newModelStatus(key string) *AIModelStatus {
	s := &AIModelStatus{Model: key, Status: ModelStatusReady, RoleCounters: map[string]AIRoleCounter{}}
	s.Label, _, s.QuotaFamily = modelKeyLabel(key)
	return s
}

// statusOf returns the effective status (expired pauses read as READY).
func (r *AIRouter) statusOf(key string, now time.Time) AIModelStatus {
	r.mu.Lock()
	defer r.mu.Unlock()
	s, ok := r.statuses[key]
	if !ok {
		return effectiveStatus(*newModelStatus(key), now)
	}
	return effectiveStatus(*s, now)
}

func effectiveStatus(s AIModelStatus, now time.Time) AIModelStatus {
	if s.Status != ModelStatusReady && s.PausedUntil <= now.Unix() {
		s.Status = ModelStatusReady
		s.PausedUntil = 0
	}
	counters := make(map[string]AIRoleCounter, len(s.RoleCounters))
	for k, v := range s.RoleCounters {
		counters[k] = v
	}
	s.RoleCounters = counters
	s.Health = healthOf(s, now)
	return s
}

// healthOf derives the badge: LIMIT while quota-paused, PAUSED for other active pauses, FAILED when
// the last call failed, OK when it succeeded, UNKNOWN when the model was never called.
func healthOf(s AIModelStatus, now time.Time) string {
	if s.Status != ModelStatusReady && s.PausedUntil > now.Unix() {
		if s.Status == ModelStatusQuotaPaused {
			return HealthLimit
		}
		return HealthPaused
	}
	// recordSuccess clears the error kind and recordFailure sets it, so the kind says which came last
	// even when both happened within the same second.
	switch {
	case s.LastErrorKind != "":
		return HealthFailed
	case s.LastOKAt > 0:
		return HealthOK
	case s.LastError != "":
		return HealthFailed // rows written before health tracking
	default:
		return HealthUnknown
	}
}

func (r *AIRouter) mutate(ctx context.Context, key string, fn func(s *AIModelStatus)) {
	r.mu.Lock()
	s, ok := r.statuses[key]
	if !ok {
		s = newModelStatus(key)
		if r.statuses == nil {
			r.statuses = map[string]*AIModelStatus{}
		}
		r.statuses[key] = s
	}
	fn(s)
	snap := *s
	counters, _ := json.Marshal(s.RoleCounters)
	r.mu.Unlock()
	if r.DB == nil {
		return
	}
	pctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 3*time.Second)
	defer cancel()
	_, _ = r.DB.ExecContext(pctx, `
		INSERT INTO trading_ai_model_status (model, status, paused_until, last_error, last_latency_ms, calls_total,
			failures_total, last_used_at, role_counters_json, last_error_kind, last_ok_at, last_fail_at, updated_at)
		VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
		ON CONFLICT(model) DO UPDATE SET status = excluded.status, paused_until = excluded.paused_until,
			last_error = excluded.last_error, last_latency_ms = excluded.last_latency_ms,
			calls_total = excluded.calls_total, failures_total = excluded.failures_total,
			last_used_at = excluded.last_used_at, role_counters_json = excluded.role_counters_json,
			last_error_kind = excluded.last_error_kind, last_ok_at = excluded.last_ok_at,
			last_fail_at = excluded.last_fail_at, updated_at = excluded.updated_at`,
		snap.Model, snap.Status, snap.PausedUntil, snap.LastError, snap.LastLatencyMs, snap.CallsTotal,
		snap.FailuresTotal, snap.LastUsedAt, string(counters), snap.LastErrorKind, snap.LastOKAt, snap.LastFailAt, r.now().Unix())
}

func (r *AIRouter) recordSuccess(ctx context.Context, role, key string, lat int64) {
	now := r.now().Unix()
	r.mutate(ctx, key, func(s *AIModelStatus) {
		s.Status, s.PausedUntil = ModelStatusReady, 0
		s.LastLatencyMs, s.LastUsedAt = lat, now
		s.LastOKAt, s.LastErrorKind = now, ""
		s.CallsTotal++
		c := s.RoleCounters[role]
		c.Calls++
		s.RoleCounters[role] = c
	})
}

func (r *AIRouter) recordFailure(ctx context.Context, role, key, reason, kind, errText string, lat int64) {
	now := r.now()
	r.mutate(ctx, key, func(s *AIModelStatus) {
		switch reason {
		case RouterReasonQuota:
			s.Status, s.PausedUntil = ModelStatusQuotaPaused, now.Add(RouterPauseDuration).Unix()
		case RouterReasonUnavailable:
			s.Status, s.PausedUntil = ModelStatusUnavailable, now.Add(RouterPauseDuration).Unix()
		}
		s.LastError, s.LastLatencyMs, s.LastUsedAt = errText, lat, now.Unix()
		s.LastErrorKind, s.LastFailAt = kind, now.Unix()
		s.CallsTotal++
		s.FailuresTotal++
		c := s.RoleCounters[role]
		c.Calls++
		c.Failures++
		s.RoleCounters[role] = c
	})
}

// Statuses returns the effective status for the single Hermes catalog model.
func (r *AIRouter) Statuses(ctx context.Context) []AIModelStatus {
	r.ensureLoaded(ctx)
	now := r.now()
	out := make([]AIModelStatus, 0, len(routerCatalog))
	for _, m := range routerCatalog {
		out = append(out, r.statusOf(m.ID, now))
	}
	return out
}

// ResetQuota sets model (or every model when "") back to READY.
func (r *AIRouter) ResetQuota(ctx context.Context, model string) int {
	r.ensureLoaded(ctx)
	model = strings.TrimSpace(model)
	r.mu.Lock()
	keys := make([]string, 0)
	for k, s := range r.statuses {
		if (model == "" || k == model) && s.Status != ModelStatusReady {
			keys = append(keys, k)
		}
	}
	r.mu.Unlock()
	for _, k := range keys {
		r.mutate(ctx, k, func(s *AIModelStatus) {
			s.Status, s.PausedUntil = ModelStatusReady, 0
		})
	}
	return len(keys)
}
