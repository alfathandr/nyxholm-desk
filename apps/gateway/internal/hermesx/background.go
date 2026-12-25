package hermesx

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/google/uuid"
)

var ErrSessionRunning = errors.New("hermesx: session already running")

const maxBackgroundRuns = 24
const maxLiveTextBytes = 8 << 20

type SessionRunInput struct {
	Chat        ChatStreamRequest `json:"chat"`
	UserMessage *StoredMessage    `json:"userMessage,omitempty"`
	Group       *GroupRunInput    `json:"group,omitempty"`
}

type GroupRunInput struct {
	Targets []string          `json:"targets"`
	Prompts map[string]string `json:"prompts"`
	Authors []string          `json:"authors"`
}

type RunPrompt struct {
	RunID       string   `json:"runId"`
	RequestID   string   `json:"requestId"`
	Generation  *int     `json:"executionGeneration,omitempty"`
	Tool        string   `json:"tool,omitempty"`
	Command     string   `json:"command,omitempty"`
	Description string   `json:"description,omitempty"`
	Question    string   `json:"question,omitempty"`
	Choices     []string `json:"choices"`
	Resolved    string   `json:"resolved,omitempty"`
	answering   bool
}

type RunPromptAnswer struct {
	TurnID    string `json:"turnId"`
	RequestID string `json:"requestId"`
	Choice    string `json:"choice,omitempty"`
	Answer    string `json:"answer,omitempty"`
}

type LiveRunTurn struct {
	StoredMessage
	Streaming bool        `json:"streaming"`
	Approvals []RunPrompt `json:"approvals,omitempty"`
	Clarifies []RunPrompt `json:"clarifies,omitempty"`
}

type GroupRunProgress struct {
	SpeakerName string   `json:"speakerName"`
	Step        int      `json:"step"`
	MaxSteps    int      `json:"maxSteps"`
	NextQueue   []string `json:"nextQueue"`
}

type SessionRunSnapshot struct {
	ID    string            `json:"id"`
	Turns []LiveRunTurn     `json:"turns"`
	Group *GroupRunProgress `json:"group,omitempty"`
}

type runningTurn struct {
	LiveRunTurn
	profileID string
	runID     string
	sessionID string
	content   strings.Builder
	reasoning strings.Builder
	tools     []map[string]any
	runtime   map[string]any
}

func (t *runningTurn) snapshot() LiveRunTurn {
	out := t.LiveRunTurn
	out.Content = t.content.String()
	out.Reasoning = t.reasoning.String()
	out.Tools, _ = json.Marshal(t.tools)
	out.Runtime, _ = json.Marshal(t.runtime)
	out.Approvals = slices.Clone(t.Approvals)
	out.Clarifies = slices.Clone(t.Clarifies)
	return out
}

type sessionRun struct {
	id      string
	scopeID string
	cancel  context.CancelFunc

	mu    sync.Mutex
	turns []*runningTurn
	group *GroupRunProgress
}

func (r *sessionRun) snapshot() SessionRunSnapshot {
	r.mu.Lock()
	defer r.mu.Unlock()
	out := SessionRunSnapshot{ID: r.id, Turns: make([]LiveRunTurn, 0, len(r.turns)), Group: r.group}
	for _, turn := range r.turns {
		out.Turns = append(out.Turns, turn.snapshot())
	}
	return out
}

func (s *Service) getSessionRun(scope, session string) *sessionRun {
	s.runMu.Lock()
	defer s.runMu.Unlock()
	r := s.sessionRuns[session]
	if r == nil || r.scopeID != scope {
		return nil
	}
	return r
}

// ActiveSessionRun summarizes a currently running background Hermes session for UI status indicators.
type ActiveSessionRun struct {
	RunID       string `json:"runId"`
	ScopeID     string `json:"scopeId"`
	SessionID   string `json:"sessionId"`
	ProfileID   string `json:"profileId,omitempty"`
	SpeakerName string `json:"speakerName,omitempty"`
	ActiveTool  string `json:"activeTool,omitempty"`
	NeedsInput  bool   `json:"needsInput,omitempty"`
}

func (s *Service) ActiveSessionRuns() []ActiveSessionRun {
	s.runMu.Lock()
	runs := make([]struct {
		session string
		run     *sessionRun
	}, 0, len(s.sessionRuns))
	for sid, r := range s.sessionRuns {
		runs = append(runs, struct {
			session string
			run     *sessionRun
		}{session: sid, run: r})
	}
	s.runMu.Unlock()

	out := make([]ActiveSessionRun, 0, len(runs))
	for _, entry := range runs {
		entry.run.mu.Lock()
		item := ActiveSessionRun{
			RunID:     entry.run.id,
			ScopeID:   entry.run.scopeID,
			SessionID: entry.session,
		}
		if entry.run.group != nil {
			item.SpeakerName = entry.run.group.SpeakerName
		}
		for i := len(entry.run.turns) - 1; i >= 0; i-- {
			turn := entry.run.turns[i]
			if item.ProfileID == "" && turn.profileID != "" {
				item.ProfileID = turn.profileID
			}
			for _, app := range turn.Approvals {
				if app.Resolved == "" {
					item.NeedsInput = true
				}
			}
			for _, cl := range turn.Clarifies {
				if cl.Resolved == "" {
					item.NeedsInput = true
				}
			}
			if turn.Streaming {
				item.ProfileID = turn.profileID
				for j := len(turn.tools) - 1; j >= 0; j-- {
					if st, _ := turn.tools[j]["status"].(string); st == "running" {
						if lbl, _ := turn.tools[j]["label"].(string); lbl != "" {
							item.ActiveTool = lbl
						} else if tl, _ := turn.tools[j]["tool"].(string); tl != "" {
							item.ActiveTool = tl
						}
						break
					}
				}
				break
			}
		}
		entry.run.mu.Unlock()
		out = append(out, item)
	}
	return out
}

func (s *Service) SessionRun(scope, session string) *SessionRunSnapshot {
	if run := s.getSessionRun(scope, session); run != nil {
		out := run.snapshot()
		return &out
	}
	return nil
}

func (s *Service) StopSessionRun(scope, session, runID string) error {
	if run := s.getSessionRun(scope, session); run != nil && run.id == runID {
		run.cancel()
		return nil
	}
	return ErrNotFound
}

// StartSessionRun accepts a turn only after its user message is durable. The chat worker
// belongs to the gateway lifetime, so requests fetching its progress may disconnect freely.
func (s *Service) StartSessionRun(ctx context.Context, scope, session string, in SessionRunInput) (SessionRunSnapshot, error) {
	if !validChatMessages(in.Chat.Messages) || (scope == AllProfilesGroupID) != (in.Group != nil) ||
		(in.UserMessage != nil && in.UserMessage.Role != "user") {
		return SessionRunSnapshot{}, ErrBadConfig
	}
	var queue []GroupTarget
	var roster []Profile
	var group GroupMeta
	var err error
	if in.Group != nil {
		queue, roster, group, err = s.prepareGroup(ctx, *in.Group, len(in.Chat.Messages))
		if err != nil {
			return SessionRunSnapshot{}, err
		}
	}
	defaults, err := s.GetRuntimeDefaults(ctx)
	if err != nil {
		return SessionRunSnapshot{}, err
	}
	in.Chat.sharedDefaults = &defaults

	s.runMu.Lock()
	defer s.runMu.Unlock()
	if s.sessionRuns[session] != nil || len(s.sessionRuns) >= maxBackgroundRuns {
		return SessionRunSnapshot{}, ErrSessionRunning
	}
	saved, err := s.GetLocalSession(ctx, scope, session)
	if err != nil {
		return SessionRunSnapshot{}, err
	}
	if in.UserMessage != nil {
		if _, err := s.SaveLocalMessage(ctx, scope, session, *in.UserMessage); err != nil {
			return SessionRunSnapshot{}, err
		}
	} else if _, err := s.DB.ExecContext(ctx, "UPDATE hermes_sessions SET updated_at=? WHERE id=?", s.Now().UnixMilli(), session); err != nil {
		return SessionRunSnapshot{}, err
	}
	workerCtx, cancel := context.WithCancel(WithModuleCallerAuth(s.WorkerContext, ModuleCallerAuthFromContext(ctx)))
	run := &sessionRun{id: uuid.NewString(), scopeID: scope, cancel: cancel}
	s.sessionRuns[session] = run
	go func() {
		defer cancel()
		defer func() {
			s.runMu.Lock()
			delete(s.sessionRuns, session)
			s.runMu.Unlock()
		}()
		if in.Group != nil {
			s.runGroup(workerCtx, run, session, in, queue, roster, group)
		} else {
			in.Chat.SessionID = saved.HermesSessionID
			if in.Chat.SessionID == "" {
				in.Chat.SessionID = session
			}
			s.runMember(workerCtx, run, session, scope, in.Chat, nil)
		}
	}()
	return SessionRunSnapshot{ID: run.id, Turns: []LiveRunTurn{}}, nil
}

func formatModuleActionOutcome(res ModuleActionResult, actErr error) (status string, detail string) {
	if actErr != nil {
		if errors.Is(actErr, ErrNotAllowed) {
			return "error", "Access denied: this profile is not authorized for module " + res.Module + " or path is forbidden."
		}
		return "error", actErr.Error()
	}
	var b strings.Builder
	if res.Summary != "" {
		b.WriteString(res.Summary)
	} else {
		b.WriteString("Completed.")
	}
	if res.Data != nil {
		if raw, err := json.Marshal(res.Data); err == nil && len(raw) > 0 {
			b.WriteString("\n")
			b.WriteString(truncateUTF8(string(raw), 12000))
		}
	}
	if !res.OK {
		return "error", b.String()
	}
	return "completed", b.String()
}

func (s *Service) runMember(ctx context.Context, run *sessionRun, session, profile string, in ChatStreamRequest, runtime map[string]any) StoredMessage {
	if runtime == nil {
		runtime = map[string]any{}
	}
	turn := &runningTurn{
		LiveRunTurn: LiveRunTurn{StoredMessage: StoredMessage{ID: uuid.NewString(), Role: "assistant", CreatedAt: s.Now().UnixMilli()}, Streaming: true},
		profileID:   profile,
		runtime:     runtime,
	}
	run.mu.Lock()
	run.turns = append(run.turns, turn)
	run.mu.Unlock()

	curIn := in
	curIn.Messages = slices.Clone(in.Messages)
	var err error
	for round := 0; round <= maxAutoModuleRounds; round++ {
		if round > 0 {
			curIn.IdempotencyKey = ""
			run.mu.Lock()
			if turn.sessionID != "" {
				curIn.SessionID = turn.sessionID
			}
			if prev := strings.TrimSpace(turn.content.String()); prev != "" {
				if turn.reasoning.Len() > 0 {
					turn.reasoning.WriteString("\n\n")
				}
				turn.reasoning.WriteString(prev)
			}
			turn.content.Reset()
			run.mu.Unlock()
		}

		err = s.consumeChat(ctx, profile, curIn, nil, func(event string, data map[string]any) {
			run.mu.Lock()
			defer run.mu.Unlock()
			turn.receive(event, data)
		}, nil)
		if err != nil || ctx.Err() != nil || s.Modules == nil || round == maxAutoModuleRounds {
			break
		}

		run.mu.Lock()
		roundText := turn.content.String()
		run.mu.Unlock()

		actions := extractModuleActions(roundText)
		if len(actions) == 0 {
			break
		}

		var resBuf strings.Builder
		resBuf.WriteString("<nyxholm-action-results>\n")
		for i, act := range actions {
			if ctx.Err() != nil {
				break
			}
			callID := fmt.Sprintf("nyx_act_%d_%d", round, i)
			toolName := "nyxholm:" + act.Module
			run.mu.Lock()
			turn.receiveTool(map[string]any{
				"toolCallId": callID,
				"tool":       toolName,
				"label":      act.Title,
				"status":     "running",
			})
			run.mu.Unlock()

			res, actErr := s.ExecuteModuleAction(ctx, profile, act)
			if res.Module == "" {
				res.Module = act.Module
			}
			if res.Action == "" {
				res.Action = act.Action
			}
			status, detail := formatModuleActionOutcome(res, actErr)

			run.mu.Lock()
			turn.receiveTool(map[string]any{
				"toolCallId": callID,
				"tool":       toolName,
				"label":      act.Title,
				"status":     status,
				"error":      status == "error",
				"result":     detail,
			})
			run.mu.Unlock()

			fmt.Fprintf(&resBuf, "[%d] %s (%s / %s: %s):\n%s\n\n", i+1, strings.ToUpper(status), act.Module, act.Action, act.Title, detail)
		}
		resBuf.WriteString("</nyxholm-action-results>\n")
		if round+1 == maxAutoModuleRounds {
			resBuf.WriteString("You have reached the automatic action step limit for this turn. Summarize all results clearly for the user WITHOUT emitting any more <nyxholm-action> tags.")
		} else {
			resBuf.WriteString("Inspect the live results above. If more steps are required to complete the user's command, emit the next <nyxholm-action> block(s). Otherwise, give your clear final answer to the user WITHOUT any <nyxholm-action> tags.")
		}

		if ctx.Err() != nil {
			break
		}
		asstMsg, _ := json.Marshal(map[string]string{"role": "assistant", "content": roundText})
		fbMsg, _ := json.Marshal(map[string]string{"role": "user", "content": resBuf.String()})
		curIn.Messages = append(curIn.Messages, asstMsg, fbMsg)
		if len(curIn.Messages) > maxChatMessages {
			curIn.Messages = curIn.Messages[len(curIn.Messages)-maxChatMessages:]
		}
	}
	cancelled := ctx.Err() != nil
	run.mu.Lock()
	turn.Streaming = false
	switch {
	case cancelled:
		turn.FinishReason = "cancelled"
		turn.Error = ""
	case err != nil:
		turn.Error = "Hermes Agent is unavailable"
		var upstream *UpstreamError
		if errors.As(err, &upstream) {
			turn.Error = upstream.Body
		}
	}
	message := turn.snapshot().StoredMessage
	runID, remoteSession := turn.runID, turn.sessionID
	run.mu.Unlock()

	// Finish writes even when the upstream request has been cancelled by Stop.
	saveCtx, cancel := context.WithTimeout(context.WithoutCancel(s.WorkerContext), 10*time.Second)
	defer cancel()
	if cancelled && runID != "" {
		stopCtx, stop := context.WithTimeout(saveCtx, 4*time.Second)
		_, _, _, _ = s.Proxy(stopCtx, profile, http.MethodPost, "/v1/runs/"+runID+"/stop", "", []byte("{}"))
		stop()
	}
	if run.scopeID == profile && remoteSession != "" {
		s.mu.Lock()
		_, err := s.DB.ExecContext(saveCtx, "UPDATE hermes_sessions SET hermes_session_id=? WHERE id=? AND profile_id=?", remoteSession, session, profile)
		s.mu.Unlock()
		if err != nil {
			slog.Warn("could not link Hermes background session", "session", session)
		}
	}
	if _, err := s.SaveLocalMessage(saveCtx, run.scopeID, session, message); err != nil {
		slog.Warn("could not persist Hermes background reply", "session", session, "message", message.ID, "err", err)
		return message
	}
	for _, artifact := range completedRunArtifacts(message) {
		if _, err := s.SaveArtifact(saveCtx, run.scopeID, session, artifact); err != nil {
			slog.Warn("could not persist Hermes background artifact", "session", session, "message", message.ID)
		}
	}
	return message
}

func str(data map[string]any, keys ...string) string {
	for _, key := range keys {
		if s, ok := data[key].(string); ok && s != "" {
			return s
		}
	}
	return ""
}

func (t *runningTurn) receive(event string, data map[string]any) {
	switch event {
	case "meta":
		t.sessionID = str(data, "sessionId")
		t.runtime["requestedModel"] = str(data, "model")
		t.runtime["requestedProvider"] = str(data, "provider")
	case "runtime":
		t.receiveRuntime(data)
	case "run":
		t.runID = str(data, "runId")
	case "delta", "reasoning":
		builder := &t.content
		if event == "reasoning" {
			builder = &t.reasoning
		}
		if text := str(data, "text"); builder.Len()+len(text) <= maxLiveTextBytes {
			builder.WriteString(text)
		} else {
			t.Error = "Hermes reply exceeded the saved output limit"
		}
	case "tool":
		t.receiveTool(data)
	case "approval", "clarify":
		t.receivePrompt(event, data)
	case "error":
		t.Error = str(data, "message")
		t.ErrorCode = str(data, "code")
	case "done":
		t.FinishReason = str(data, "finishReason")
		if code := str(data, "errorCode"); code != "" {
			t.ErrorCode = code
		}
		if usage, ok := data["usage"].(map[string]any); ok {
			t.Usage, _ = json.Marshal(map[string]any{
				"inputTokens":     firstMetric(usage, "prompt_tokens", "input_tokens"),
				"outputTokens":    firstMetric(usage, "completion_tokens", "output_tokens"),
				"totalTokens":     usage["total_tokens"],
				"cacheReadTokens": usage["cache_read_tokens"],
			})
		}
		if runtime, ok := data["runtime"].(map[string]any); ok {
			t.receiveRuntime(runtime)
		}
	}
}

func (t *runningTurn) receiveRuntime(runtime map[string]any) {
	for field, key := range map[string]string{"provider": "provider", "model": "model", "routeSource": "route_source"} {
		if value := str(runtime, key); value != "" {
			t.runtime[field] = value
		}
	}
}

func firstMetric(data map[string]any, a, b string) any {
	if data[a] != nil {
		return data[a]
	}
	return data[b]
}

func (t *runningTurn) receiveTool(data map[string]any) {
	status := "running"
	switch strings.ToLower(str(data, "status")) {
	case "completed", "done":
		status = "completed"
	case "error", "failed":
		status = "error"
	}
	if data["error"] == true {
		status = "error"
	}
	id := str(data, "toolCallId", "call_id", "tool")
	if id == "" {
		id = uuid.NewString()
	}
	tool := map[string]any{"id": id, "tool": str(data, "tool", "name"), "label": str(data, "label", "preview", "tool"), "status": status, "emoji": str(data, "emoji"), "detail": str(data, "result", "output")}
	for i, old := range t.tools {
		if old["id"] == id {
			t.tools[i] = tool
			return
		}
	}
	if len(t.tools) < 256 {
		t.tools = append(t.tools, tool)
	}
}

func (t *runningTurn) receivePrompt(event string, data map[string]any) {
	p := RunPrompt{
		RunID: str(data, "run_id", "runId"), RequestID: str(data, "request_id", "prompt_id", "id"),
		Tool: str(data, "tool"), Command: str(data, "command"), Description: str(data, "description", "reason"),
		Question: str(data, "question", "prompt"), Choices: []string{},
	}
	if p.RequestID == "" {
		return
	}
	if p.RunID == "" {
		p.RunID = t.runID
	} else {
		t.runID = p.RunID
	}
	if generation, ok := data["execution_generation"].(float64); ok {
		value := int(generation)
		p.Generation = &value
	}
	if choices, ok := data["choices"].([]any); ok {
		for _, item := range choices {
			if choice, ok := item.(string); ok {
				p.Choices = append(p.Choices, choice)
			}
		}
	}
	target := &t.Clarifies
	if event == "approval" {
		target = &t.Approvals
		if len(p.Choices) == 0 {
			p.Choices = []string{"once", "session", "deny"}
		}
	}
	for _, previous := range *target {
		if previous.RequestID == p.RequestID && previous.RunID == p.RunID {
			return
		}
	}
	if len(*target) < 64 {
		*target = append(*target, p)
	}
}

func (s *Service) AnswerSessionRun(ctx context.Context, scope, session, runID string, answer RunPromptAnswer) error {
	run := s.getSessionRun(scope, session)
	if run == nil || run.id != runID {
		return ErrNotFound
	}
	kind, value := "clarify", answer.Answer
	if answer.Choice != "" {
		kind, value = "approval", answer.Choice
	}
	if strings.TrimSpace(value) == "" {
		return ErrBadConfig
	}

	run.mu.Lock()
	for _, turn := range run.turns {
		if turn.ID != answer.TurnID || !turn.Streaming {
			continue
		}
		prompts := &turn.Clarifies
		if kind == "approval" {
			prompts = &turn.Approvals
		}
		for i, prompt := range *prompts {
			if prompt.RequestID != answer.RequestID || prompt.RunID == "" || prompt.Resolved != "" || prompt.answering {
				continue
			}
			if kind == "approval" && !slices.Contains(prompt.Choices, value) {
				run.mu.Unlock()
				return ErrBadConfig
			}
			(*prompts)[i].answering = true
			run.mu.Unlock()

			body := map[string]any{"request_id": prompt.RequestID}
			if prompt.Generation != nil {
				body["execution_generation"] = *prompt.Generation
			}
			if kind == "approval" {
				body["choice"] = value
			} else {
				body["answer"] = value
			}
			raw, _ := json.Marshal(body)
			_, _, _, err := s.Proxy(ctx, turn.profileID, http.MethodPost, "/v1/runs/"+prompt.RunID+"/"+kind, "", raw)
			run.mu.Lock()
			(*prompts)[i].answering = false
			if err == nil {
				(*prompts)[i].Resolved = value
			}
			run.mu.Unlock()
			return err
		}
	}
	run.mu.Unlock()
	return ErrNotFound
}
