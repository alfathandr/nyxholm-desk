package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/exnessacct"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/middleware"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/owner"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

const (
	deskWorkers        = 4
	deskQueueSize      = 256
	deskJobTimeout     = 90 * time.Second
	deskInlineWait     = 2 * time.Second
	deskSystemThrottle = 2 * time.Minute
	deskCleanupEvery   = 24 * time.Hour
)

// deskPipe logs every trading event first, then composes and dispatches WhatsApp text from a bounded worker pool.
type deskPipe struct {
	f          *Features
	composer   *tradingx.MessageComposer
	jobs       chan deskJob
	inlineWait time.Duration
	now        func() time.Time
	// connected and send are replaceable in tests.
	connected func(ctx context.Context) bool
	send      func(ctx context.Context, number, text string) (reason string)
	tests     *middleware.WindowLimiter // test messages, by user

	mu       sync.Mutex
	throttle map[string]time.Time
}

type deskJob struct {
	row      tradingx.DeskEvent
	acct     tradingx.DeskAccount
	det      string
	numbers  []string
	chart    string // guest chart link appended to every WhatsApp notification
	useLLM   bool
	done     chan deskOutcome
	enqueued time.Time
}

type deskOutcome struct {
	reason      string // "" when at least one message was sent
	status      string
	sentCount   int
	failedCount int
}

type deskDeliveryDetail struct {
	To            string `json:"to,omitempty"` // masked
	Reason        string `json:"reason,omitempty"`
	ComposerError string `json:"composerError,omitempty"`
}

var deskPipes sync.Map // *Features -> *deskPipe

// deskPipeline returns the per-Features pipeline and registers the router hook on first use.
func (f *Features) deskPipeline() *deskPipe {
	if v, ok := deskPipes.Load(f); ok {
		return v.(*deskPipe)
	}
	router := f.tradingAIRouter()
	p := &deskPipe{
		f:          f,
		jobs:       make(chan deskJob, deskQueueSize),
		inlineWait: deskInlineWait,
		now:        time.Now,
		throttle:   map[string]time.Time{},
		connected:  f.waReady,
		send:       f.sendWhatsApp,
		tests:      middleware.NewWindowLimiter(middleware.WindowRule{Max: 1, Window: notifTestEvery}),
	}
	p.composer = &tradingx.MessageComposer{
		LLM:     &deskLLM{f: f, router: router},
		Base:    func(ctx context.Context) (tradingx.AIConfig, error) { return tradingx.LoadAIConfig(ctx, f.St.DB) },
		Timeout: tradingx.DefaultComposerTimeout,
	}
	actual, loaded := deskPipes.LoadOrStore(f, p)
	if loaded {
		return actual.(*deskPipe)
	}
	for i := 0; i < deskWorkers; i++ {
		go p.worker()
	}
	router.AddHook(&deskRouterHook{p: p})
	return p
}

// deskLLM runs the router only when its transport is usable (same precheck as the engine path).
type deskLLM struct {
	f      *Features
	router *tradingx.AIRouter
}

func (d *deskLLM) Invoke(ctx context.Context, role string, req tradingx.AIRouterRequest) (tradingx.AIRouterResult, error) {
	if pre := d.f.precheckTradingAIRoute(ctx, d.router, role, req.Base); pre.status != 0 {
		return tradingx.AIRouterResult{}, fmt.Errorf("composer route unavailable: %s", pre.detail)
	}
	return d.router.Invoke(ctx, role, req)
}

// deskRouterHook writes router fallbacks and total failures to desk_events.
type deskRouterHook struct{ p *deskPipe }

func (h *deskRouterHook) OnFallback(_ context.Context, ev tradingx.AIRouterEvent) {
	raw, _ := json.Marshal(ev)
	te := tradingx.TradeNotificationEvent{
		Event: "router_fallback", Severity: "warning", Category: tradingx.CategorySystemHealth,
		Reason: ev.Message, Model: tradingx.FlexString(ev.ToModel),
	}
	go h.p.ingest(h.p.f.asDeskOwner(context.Background()), te, raw, ingestOpts{noLLM: true, throttleKey: "fb:" + ev.Role + ":" + ev.ToModel, composerRole: ev.Role == tradingx.RoleWhatsAppMessageComposer})
}

func (h *deskRouterHook) OnAllFailed(_ context.Context, err *tradingx.AllModelsFailedError) {
	payload := map[string]any{"role": err.Role, "attempts": err.Attempts, "error": err.Error()}
	raw, _ := json.Marshal(payload)
	label := err.Role
	if def, ok := tradingx.LookupRouterRole(err.Role); ok {
		label = def.Label
	}
	te := tradingx.TradeNotificationEvent{
		Event: "llm_all_failed", Severity: "critical", Category: tradingx.CategorySystemHealth,
		Reason: fmt.Sprintf("Semua model AI untuk peran %s gagal. Engine menahan entry baru.", label),
	}
	go h.p.ingest(h.p.f.asDeskOwner(context.Background()), te, raw, ingestOpts{noLLM: true, throttleKey: "fail:" + err.Role, composerRole: err.Role == tradingx.RoleWhatsAppMessageComposer})
}

type ingestOpts struct {
	noLLM        bool
	throttleKey  string
	composerRole bool
}

type ingestResult struct {
	id     string
	status string
	done   chan deskOutcome
}

func (p *deskPipe) throttled(key string) bool {
	if key == "" {
		return false
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	now := p.now()
	if last, ok := p.throttle[key]; ok && now.Sub(last) < deskSystemThrottle {
		return true
	}
	p.throttle[key] = now
	return false
}

func (f *Features) deskAccount(ctx context.Context, id string) (tradingx.DeskAccount, string) {
	if f.ExnessAcct == nil {
		return tradingx.DeskAccount{ID: id}, id
	}
	var (
		a   exnessacct.Account
		err error
	)
	if strings.TrimSpace(id) == "" {
		a, err = f.ExnessAcct.Active(ctx)
	} else {
		a, err = f.ExnessAcct.Get(ctx, id)
	}
	if err != nil {
		return tradingx.DeskAccount{ID: id}, id
	}
	t := a.AccountType
	if t == "" || t == "auto" {
		t = a.DetectedAccountType
	}
	return tradingx.DeskAccount{ID: a.ID, Alias: a.Alias, Type: tradingx.AccountTypeLabel(t, a.Currency), Currency: a.Currency}, a.ID
}

// ingest logs ev (log-first), decides delivery, and queues compose + dispatch. It never waits on WhatsApp or the LLM.
func (p *deskPipe) ingest(ctx context.Context, ev tradingx.TradeNotificationEvent, raw json.RawMessage, o ingestOpts) ingestResult {
	f := p.f
	category := strings.TrimSpace(ev.Category)
	if !tradingx.ValidCategory(category) {
		category, _ = tradingx.EventCategory(ev.Event)
	}
	now := p.now()
	// Free text may quote broker errors or AI output: no secret, token or phone leaves the gateway.
	ev.Reason = tradingx.SanitizeFreeText(ev.Reason)
	ev.Result = tradingx.FlexString(tradingx.SanitizeFreeText(string(ev.Result)))
	rawAccountID := strings.TrimSpace(ev.AccountID)
	if rawAccountID == "" {
		rawAccountID = owner.AccountFrom(ctx)
	}
	acct, accountID := f.deskAccount(ctx, rawAccountID)
	ev.AccountID = accountID
	row := tradingx.NewDeskEvent(now)
	row.UserID = owner.From(ctx)
	row.AccountID, row.AccountAlias, row.AccountType = accountID, acct.Alias, acct.Type
	row.Instrument = strings.TrimSpace(ev.Instrument)
	row.Category, row.Event, row.Severity = category, strings.ToLower(strings.TrimSpace(ev.Event)), tradingx.DeskSeverity(ev.Severity)
	if len(raw) > 0 && json.Valid(raw) {
		row.StructuredPayload = tradingx.RedactJSON(raw)
	}
	det := tradingx.FormatDeskMessage(ev, f.TradingFX, acct, now)
	row.RenderedMessage = det

	detail := deskDeliveryDetail{}
	status := tradingx.DeliveryQueued
	admin := f.ownerIsAdmin(ctx)
	settings, _ := tradingx.LoadDeskSettings(ctx, f.St.DB)
	// Numbers and categories belong to the target Exness account of the owner.
	cfg, err := tradingx.LoadAccountNotificationSettings(ctx, f.St.DB, accountID)
	numbers := cfg.EffectiveNumbers()
	switch {
	case row.Severity == tradingx.DeskSeverityInfo && category != tradingx.CategoryDailyReport && !settings.SendInfoToWA:
		status = tradingx.DeliverySkippedInfo
	case o.composerRole:
		status, detail.Reason = tradingx.DeliveryNotApplicable, "composer_role"
	case p.throttled(o.throttleKey):
		status, detail.Reason = tradingx.DeliveryNotApplicable, "throttled"
	case err != nil:
		status, detail.Reason = tradingx.DeliveryFailed, "config_unavailable"
	case !cfg.Enabled || len(numbers) == 0:
		status = tradingx.DeliveryDisabled
	case !cfg.Wants(category):
		status, detail.Reason = tradingx.DeliveryNotApplicable, "category_off"
	default:
		detail.To = tradingx.MaskWARecipients(numbers)
	}
	row.WADeliveryStatus = status
	row.WADeliveryDetail = mustJSON(detail)

	// Log first: the row exists before any WhatsApp call, whatever happens next.
	if err := tradingx.InsertDeskEvent(ctx, f.St.DB, row); err != nil && f.Log != nil {
		f.Log.Error("desk event insert failed", "event", row.Event, "err", err)
	}
	res := ingestResult{id: row.ID, status: status}
	if status != tradingx.DeliveryQueued {
		return res
	}
	job := deskJob{
		row: row, acct: acct, det: det, numbers: numbers,
		chart:  f.GuestChartURL(),
		useLLM: admin && settings.ComposerEnabled && !o.noLLM && row.Severity != tradingx.DeskSeverityCritical,
		done:   make(chan deskOutcome, 1), enqueued: now,
	}
	select {
	case p.jobs <- job:
		res.done = job.done
	default:
		d := deskDeliveryDetail{To: detail.To, Reason: "queue_full"}
		_ = tradingx.UpdateDeskEventDelivery(ctx, f.St.DB, row.ID, tradingx.DeliveryFailed, d)
		res.status = tradingx.DeliveryFailed
		if f.Log != nil {
			f.Log.Warn("desk event queue full", "event", row.Event)
		}
	}
	return res
}

func mustJSON(v any) json.RawMessage {
	b, err := json.Marshal(v)
	if err != nil {
		return json.RawMessage(`{}`)
	}
	return b
}

func (p *deskPipe) worker() {
	for j := range p.jobs {
		p.process(j)
	}
}

func (p *deskPipe) process(j deskJob) {
	f := p.f
	ctx, cancel := context.WithTimeout(context.Background(), deskJobTimeout)
	defer cancel()
	text, composer, compErr := j.det, "deterministic", ""
	if j.useLLM {
		res := p.composer.Compose(ctx, tradingx.ComposeInput{Event: j.row, Account: j.acct, Deterministic: j.det, NowWib: tradingx.FormatTSWib(p.now())})
		text, composer, compErr = res.Text, res.Composer, res.Err
	}
	if text != j.row.RenderedMessage || composer != j.row.Composer {
		_ = tradingx.UpdateDeskEventMessage(ctx, f.St.DB, j.row.ID, text, composer)
	}
	msg := appendPublicChartLink(text, j.chart)
	out := deskOutcome{status: tradingx.DeliverySent}
	if !p.connected(ctx) {
		out.reason = waNotConnected
		out.failedCount = len(j.numbers)
	} else {
		reasons := []string{}
		for _, num := range j.numbers {
			if r := p.send(ctx, num, msg); r != "" {
				out.failedCount++
				reasons = append(reasons, r)
			} else {
				out.sentCount++
			}
		}
		if len(reasons) > 0 {
			out.reason = reasons[0]
		}
	}
	if out.sentCount == 0 && out.reason != "" {
		out.status = tradingx.DeliveryFailed
		if f.Log != nil {
			f.Log.Warn("trading WhatsApp notification failed", "event", j.row.Event, "category", j.row.Category, "reason", out.reason)
		}
	} else if out.failedCount > 0 && f.Log != nil {
		f.Log.Warn("trading WhatsApp notification partially failed", "event", j.row.Event, "sent", out.sentCount, "failed", out.failedCount, "reason", out.reason)
	}
	detail := deskDeliveryDetail{To: tradingx.MaskWARecipients(j.numbers), Reason: out.reason, ComposerError: compErr}
	_ = tradingx.UpdateDeskEventDelivery(ctx, f.St.DB, j.row.ID, out.status, detail)
	j.done <- out
}

// handleInternalTradingNotificationEvent logs the event, then queues WhatsApp delivery.
func (f *Features) handleInternalTradingNotificationEvent(ctx context.Context, w http.ResponseWriter, r *http.Request) {
	body, err := io.ReadAll(io.LimitReader(r.Body, 256<<10))
	if err != nil {
		http.Error(w, "invalid body", http.StatusBadRequest)
		return
	}
	var ev tradingx.TradeNotificationEvent
	if err := json.Unmarshal(body, &ev); err != nil {
		http.Error(w, "invalid json", http.StatusBadRequest)
		return
	}
	if c := strings.TrimSpace(ev.Category); !tradingx.ValidCategory(c) {
		if _, ok := tradingx.EventCategory(ev.Event); !ok {
			http.Error(w, "unsupported event type", http.StatusBadRequest)
			return
		}
	}
	p := f.deskPipeline()
	res := p.ingest(ctx, ev, body, ingestOpts{})
	w.Header().Set("X-Desk-Event-Id", res.id)
	if res.done == nil {
		w.WriteHeader(http.StatusNoContent)
		return
	}
	timer := time.NewTimer(p.inlineWait)
	defer timer.Stop()
	select {
	case out := <-res.done:
		// The engine sends the event again when nothing went out, unless WhatsApp is not set up at all.
		switch {
		case out.sentCount > 0:
			resp := map[string]any{"sentCount": out.sentCount, "failedCount": out.failedCount}
			if out.reason != "" {
				resp["detail"] = out.reason
			}
			writeJSON(w, http.StatusOK, resp)
		case out.reason == waNotConnected:
			w.WriteHeader(http.StatusNoContent)
		default:
			writeJSON(w, http.StatusOK, map[string]any{"sentCount": 0, "failedCount": max(1, out.failedCount), "detail": out.reason})
		}
	case <-timer.C:
		writeJSON(w, http.StatusAccepted, map[string]string{"id": res.id, "status": tradingx.DeliveryQueued})
	case <-ctx.Done():
		writeJSON(w, http.StatusAccepted, map[string]string{"id": res.id, "status": tradingx.DeliveryQueued})
	}
}

func deskQueryFromRequest(r *http.Request) (tradingx.DeskEventQuery, error) {
	v := r.URL.Query()
	q := tradingx.DeskEventQuery{
		AccountID: v.Get("accountId"), Category: v.Get("category"), Severity: v.Get("severity"),
		DateWib: v.Get("dateWib"), From: v.Get("from"), To: v.Get("to"), Q: v.Get("q"), Cursor: v.Get("cursor"),
	}
	if s := strings.TrimSpace(v.Get("limit")); s != "" {
		n, err := strconv.Atoi(s)
		if err != nil || n < 1 {
			return q, fmt.Errorf("%w: limit must be a positive integer", tradingx.ErrInvalidDeskQuery)
		}
		q.Limit = n
	}
	return q, nil
}

type deskEventsListResponse struct {
	Events     []tradingx.DeskEvent `json:"events"`
	NextCursor string               `json:"nextCursor"`
}

func (f *Features) serveDeskEventsRead(w http.ResponseWriter, r *http.Request, id string) {
	if id != "" {
		ev, err := tradingx.GetDeskEvent(r.Context(), f.St.DB, id)
		switch {
		case errors.Is(err, tradingx.ErrDeskEventNotFound):
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Event tidak ditemukan")
		case err != nil:
			problem.Write(w, r, http.StatusInternalServerError, "internal", "Gagal membaca event desk")
		default:
			writeJSON(w, http.StatusOK, ev)
		}
		return
	}
	q, err := deskQueryFromRequest(r)
	if err == nil {
		var events []tradingx.DeskEvent
		var next string
		events, next, err = tradingx.ListDeskEvents(r.Context(), f.St.DB, q)
		if err == nil {
			writeJSON(w, http.StatusOK, deskEventsListResponse{Events: events, NextCursor: next})
			return
		}
	}
	if errors.Is(err, tradingx.ErrInvalidDeskQuery) {
		problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, err.Error())
		return
	}
	problem.Write(w, r, http.StatusInternalServerError, "internal", "Gagal membaca event desk")
}

// TradingEventSettingsHandler serves /v1/trading/events/settings: the switches of the pipeline, for the admin.
func (f *Features) TradingEventSettingsHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx := r.Context()
		switch r.Method {
		case http.MethodGet:
			s, err := tradingx.LoadDeskSettings(ctx, f.St.DB)
			if err != nil {
				problem.Write(w, r, http.StatusInternalServerError, "internal", "Gagal membaca pengaturan event desk")
				return
			}
			writeJSON(w, http.StatusOK, s)
		case http.MethodPut:
			var in struct {
				ComposerEnabled *bool `json:"composerEnabled"`
				SendInfoToWA    *bool `json:"sendInfoToWa"`
			}
			dec := json.NewDecoder(io.LimitReader(r.Body, 4<<10))
			dec.DisallowUnknownFields()
			if err := dec.Decode(&in); err != nil {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
				return
			}
			cur, err := tradingx.LoadDeskSettings(ctx, f.St.DB)
			if err != nil {
				problem.Write(w, r, http.StatusInternalServerError, "internal", "Gagal membaca pengaturan event desk")
				return
			}
			if in.ComposerEnabled != nil {
				cur.ComposerEnabled = *in.ComposerEnabled
			}
			if in.SendInfoToWA != nil {
				cur.SendInfoToWA = *in.SendInfoToWA
			}
			saved, err := tradingx.SaveDeskSettings(ctx, f.St.DB, cur)
			if err != nil {
				problem.Write(w, r, http.StatusInternalServerError, "internal", "Gagal menyimpan pengaturan event desk")
				return
			}
			f.record(ctx, "trading.events.settings.update", "success", map[string]string{
				"composerEnabled": strconv.FormatBool(saved.ComposerEnabled),
				"sendInfoToWa":    strconv.FormatBool(saved.SendInfoToWA),
			})
			writeJSON(w, http.StatusOK, saved)
		default:
			problem.Write(w, r, http.StatusMethodNotAllowed, "method_not_allowed", "Method not allowed")
		}
	})
}

// TradingEventsHandler serves /v1/trading/events and /v1/trading/events/{id}: the events of the caller's own engine.
func (f *Features) TradingEventsHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rest := strings.Trim(strings.TrimPrefix(r.URL.Path, "/v1/trading/events"), "/")
		switch {
		case r.Method != http.MethodGet:
			problem.Write(w, r, http.StatusMethodNotAllowed, "method_not_allowed", "Method not allowed")
		case rest == "":
			f.serveDeskEventsRead(w, r, "")
		case !strings.Contains(rest, "/"):
			f.serveDeskEventsRead(w, r, rest)
		default:
			problem.Write(w, r, http.StatusNotFound, problem.CodeNotFound, "Not Found")
		}
	})
}

// handleInternalTradingEventsRead serves GET /internal/trading/events[/{id}] to trading-engine (MCP read path).
func (f *Features) handleInternalTradingEventsRead(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	id := strings.Trim(strings.TrimPrefix(r.URL.Path, "/internal/trading/events"), "/")
	if strings.Contains(id, "/") {
		http.NotFound(w, r)
		return
	}
	f.serveDeskEventsRead(w, r, id)
}

// RunDeskEventsCleanup registers the router hook and deletes desk events older than 180 days once a day.
func (f *Features) RunDeskEventsCleanup(ctx context.Context) {
	f.deskPipeline()
	run := func() {
		n, err := tradingx.CleanupDeskEvents(ctx, f.St.DB, time.Now(), tradingx.DeskEventRetention)
		if err != nil && f.Log != nil && ctx.Err() == nil {
			f.Log.Warn("desk events cleanup failed", "err", err)
		} else if n > 0 && f.Log != nil {
			f.Log.Info("desk events cleanup", "deleted", n)
		}
	}
	run()
	t := time.NewTicker(deskCleanupEvery)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			run()
		}
	}
}
