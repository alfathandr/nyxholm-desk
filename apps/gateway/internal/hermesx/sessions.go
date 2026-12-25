package hermesx

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"strconv"
	"strings"
	"time"

	"github.com/google/uuid"
)

// DefaultRetentionDays is the default auto-cleanup threshold for stale unpinned sessions.
// Pinned sessions are ALWAYS protected from automatic cleanup. 0 disables auto-cleanup.
const DefaultRetentionDays = 90

const (
	retentionSettingKey = "retention_days"
	maxPresetsPerProf   = 40
	maxTagsPerSession   = 12
)

// MarkdownSystemInstructions is always layered onto Hermes's core system prompt so responses
// arrive in clean GitHub-Flavored Markdown (.md) optimized for Nyxholm's rich Markdown preview bubbles.
const MarkdownSystemInstructions = `Always format your responses in clean, well-structured GitHub-Flavored Markdown (.md):
- Use headings (##, ###), bullet/numbered lists, bold labels, and horizontal rules to keep replies scannable.
- Use standard Markdown tables (| Col 1 | Col 2 |) whenever presenting structured data, comparisons, status checks, or summaries.
- Use fenced code blocks with explicit language tags (e.g. ` + "```bash" + `, ` + "```ts" + `, ` + "```go" + `, ` + "```json" + `, ` + "```yaml" + `, ` + "```mermaid" + `) for commands, configs, logs, code, and diagrams.
- Use LaTeX math ($...$ inline, $$...$$ display) when presenting formulas or equations.
- Use task lists (- [ ] / - [x]) for checklists and blockquotes (>) for important notes or warnings.`

// ArtifactSystemInstructions is layered onto Hermes's core system prompt when artifacts are enabled,
// teaching the agent to emit structured <hermes-artifact> deliverables that Nyxholm persists per session.
const ArtifactSystemInstructions = `When you create a substantial standalone deliverable, such as a document, report, plan, interactive HTML preview, SVG diagram, Mermaid diagram, code module, configuration file, JSON dataset, or CSV table, wrap it in a <hermes-artifact> block so the user can view, version, and revisit it in this session's Artifacts panel:

<hermes-artifact identifier="short-kebab-slug" type="markdown|html|svg|code|mermaid|json|csv|text" title="Clear Human Title" language="optional-code-language">
...full artifact content...
</hermes-artifact>

Rules:
- Reuse the same identifier when revising an existing artifact in this session to create a new version.
- Use type="html" for self-contained HTML/CSS/JS previews, type="svg" for SVG graphics, type="mermaid" for Mermaid diagrams, type="markdown" for rich documents/reports, type="code" with language="..." for source files, type="csv" for tables, type="json" for structured JSON.
- Always provide the complete content inside the block (no placeholders). Keep brief explanation outside the block.`

var artifactKindOK = map[string]bool{
	"markdown": true,
	"html":     true,
	"svg":      true,
	"code":     true,
	"mermaid":  true,
	"json":     true,
	"csv":      true,
	"text":     true,
}

// LocalSession is a persisted Nyxholm chat session for a Hermes profile.
// Pinned sessions are always protected from stale-session cleanup.
type LocalSession struct {
	ID              string   `json:"id"`
	ProfileID       string   `json:"profileId"`
	HermesSessionID string   `json:"hermesSessionId,omitempty"`
	Title           string   `json:"title"`
	Source          string   `json:"source"`
	Model           string   `json:"model,omitempty"`
	Provider        string   `json:"provider,omitempty"`
	Pinned          bool     `json:"pinned"`
	Archived        bool     `json:"archived"`
	Tags            []string `json:"tags"`
	MessageCount    int      `json:"messageCount"`
	ArtifactCount   int      `json:"artifactCount"`
	CreatedAt       int64    `json:"createdAt"`
	UpdatedAt       int64    `json:"updatedAt"`
}

// LocalSessionPatch describes partial updates to a LocalSession.
type LocalSessionPatch struct {
	Title           *string   `json:"title"`
	HermesSessionID *string   `json:"hermesSessionId"`
	Model           *string   `json:"model"`
	Provider        *string   `json:"provider"`
	Pinned          *bool     `json:"pinned"`
	Archived        *bool     `json:"archived"`
	Tags            *[]string `json:"tags"`
}

// StoredMessage is one persisted chat turn inside a LocalSession.
type StoredMessage struct {
	ID           string          `json:"id"`
	SessionID    string          `json:"sessionId"`
	Role         string          `json:"role"`
	Content      string          `json:"content"`
	Reasoning    string          `json:"reasoning,omitempty"`
	Attachments  json.RawMessage `json:"attachments,omitempty"`
	Tools        json.RawMessage `json:"tools,omitempty"`
	Usage        json.RawMessage `json:"usage,omitempty"`
	Runtime      json.RawMessage `json:"runtime,omitempty"`
	FinishReason string          `json:"finishReason,omitempty"`
	ErrorCode    string          `json:"errorCode,omitempty"`
	Error        string          `json:"error,omitempty"`
	Seq          int             `json:"seq"`
	CreatedAt    int64           `json:"createdAt"`
}

// Artifact is a persisted deliverable created by Hermes (or saved by the user) inside a session.
type Artifact struct {
	ID         string `json:"id"`
	SessionID  string `json:"sessionId"`
	ProfileID  string `json:"profileId"`
	MessageID  string `json:"messageId,omitempty"`
	Identifier string `json:"identifier"`
	Title      string `json:"title"`
	Kind       string `json:"kind"`
	Language   string `json:"language,omitempty"`
	Content    string `json:"content"`
	Version    int    `json:"version"`
	CreatedAt  int64  `json:"createdAt"`
	UpdatedAt  int64  `json:"updatedAt"`
}

// Preset is a reusable quick-prompt template scoped to a Hermes profile.
type Preset struct {
	ID        string `json:"id"`
	ProfileID string `json:"profileId"`
	Title     string `json:"title"`
	Prompt    string `json:"prompt"`
	Position  int    `json:"position"`
	CreatedAt int64  `json:"createdAt"`
}

// SearchHit represents a cross-session full-text search match across titles, tags, messages, and artifacts.
type SearchHit struct {
	SessionID  string   `json:"sessionId"`
	Title      string   `json:"title"`
	MatchKind  string   `json:"matchKind"` // "session" | "message" | "artifact"
	Snippet    string   `json:"snippet"`
	ArtifactID string   `json:"artifactId,omitempty"`
	Pinned     bool     `json:"pinned"`
	Archived   bool     `json:"archived"`
	Tags       []string `json:"tags"`
	UpdatedAt  int64    `json:"updatedAt"`
}

func normalizeTags(in []string) []string {
	out := make([]string, 0, len(in))
	seen := map[string]bool{}
	for _, raw := range in {
		tag := strings.TrimSpace(strings.ToLower(strings.TrimPrefix(raw, "#")))
		if tag == "" || len(tag) > 32 || seen[tag] {
			continue
		}
		seen[tag] = true
		out = append(out, tag)
		if len(out) >= maxTagsPerSession {
			break
		}
	}
	return out
}

func decodeTags(raw string) []string {
	if raw == "" || raw == "[]" {
		return []string{}
	}
	var out []string
	if json.Unmarshal([]byte(raw), &out) != nil || out == nil {
		return []string{}
	}
	return out
}

func encodeTags(tags []string) string {
	norm := normalizeTags(tags)
	b, err := json.Marshal(norm)
	if err != nil {
		return "[]"
	}
	return string(b)
}

func scanSession(row interface{ Scan(...any) error }) (LocalSession, error) {
	var ls LocalSession
	var pinned, archived int
	var tagsRaw string
	if err := row.Scan(
		&ls.ID, &ls.ProfileID, &ls.HermesSessionID, &ls.Title, &ls.Source,
		&ls.Model, &ls.Provider, &pinned, &archived, &tagsRaw,
		&ls.MessageCount, &ls.ArtifactCount, &ls.CreatedAt, &ls.UpdatedAt,
	); err != nil {
		return LocalSession{}, err
	}
	ls.Pinned = pinned != 0
	ls.Archived = archived != 0
	ls.Tags = decodeTags(tagsRaw)
	return ls, nil
}

// ListLocalSessions returns all stored sessions for a profile (pinned first, then most recently updated).
func (s *Service) ListLocalSessions(ctx context.Context, profileID string) ([]LocalSession, error) {
	if err := s.ensureScopeExists(ctx, profileID); err != nil {
		return nil, err
	}
	rows, err := s.DB.QueryContext(ctx, `SELECT id,profile_id,hermes_session_id,title,source,model,provider,pinned,archived,tags_json,message_count,artifact_count,created_at,updated_at
		FROM hermes_sessions WHERE profile_id=? ORDER BY pinned DESC, updated_at DESC, created_at DESC`, profileID)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []LocalSession{}
	for rows.Next() {
		ls, err := scanSession(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, ls)
	}
	return out, rows.Err()
}

// GetLocalSession returns one local session owned by profileID.
func (s *Service) GetLocalSession(ctx context.Context, profileID, sessionID string) (LocalSession, error) {
	ls, err := scanSession(s.DB.QueryRowContext(ctx, `SELECT id,profile_id,hermes_session_id,title,source,model,provider,pinned,archived,tags_json,message_count,artifact_count,created_at,updated_at
		FROM hermes_sessions WHERE id=? AND profile_id=?`, sessionID, profileID))
	if errors.Is(err, sql.ErrNoRows) {
		return LocalSession{}, ErrNotFound
	}
	return ls, err
}

// CreateLocalSession creates a new local session for profileID.
func (s *Service) CreateLocalSession(ctx context.Context, profileID, title, hermesSessionID, source, model, provider string) (LocalSession, error) {
	if err := s.ensureScopeExists(ctx, profileID); err != nil {
		return LocalSession{}, err
	}
	title = strings.TrimSpace(title)
	if len(title) > 200 {
		title = title[:200]
	}
	source = strings.TrimSpace(source)
	if source == "" {
		source = "nyxholm"
	}
	now := s.Now().UnixMilli()
	id := uuid.NewString()
	_, err := s.DB.ExecContext(ctx, `INSERT INTO hermes_sessions(id,profile_id,hermes_session_id,title,source,model,provider,pinned,archived,tags_json,message_count,artifact_count,created_at,updated_at)
		VALUES(?,?,?,?,?,?,?,0,0,'[]',0,0,?,?)`,
		id, profileID, strings.TrimSpace(hermesSessionID), title, source, strings.TrimSpace(model), strings.TrimSpace(provider), now, now)
	if err != nil {
		return LocalSession{}, err
	}
	return s.GetLocalSession(ctx, profileID, id)
}

// UpdateLocalSession updates core metadata of a local session.
func (s *Service) UpdateLocalSession(ctx context.Context, profileID, sessionID string, title, hermesSessionID, model, provider *string) (LocalSession, error) {
	return s.UpdateLocalSessionPatch(ctx, profileID, sessionID, LocalSessionPatch{
		Title:           title,
		HermesSessionID: hermesSessionID,
		Model:           model,
		Provider:        provider,
	})
}

// UpdateLocalSessionPatch applies partial updates (including pin, archive, and tags) to a local session.
func (s *Service) UpdateLocalSessionPatch(ctx context.Context, profileID, sessionID string, patch LocalSessionPatch) (LocalSession, error) {
	cur, err := s.GetLocalSession(ctx, profileID, sessionID)
	if err != nil {
		return LocalSession{}, err
	}
	touchUpdated := false
	if patch.Title != nil {
		t := strings.TrimSpace(*patch.Title)
		if len(t) > 200 {
			t = t[:200]
		}
		cur.Title = t
		touchUpdated = true
	}
	if patch.HermesSessionID != nil {
		cur.HermesSessionID = strings.TrimSpace(*patch.HermesSessionID)
		touchUpdated = true
	}
	if patch.Model != nil {
		cur.Model = strings.TrimSpace(*patch.Model)
	}
	if patch.Provider != nil {
		cur.Provider = strings.TrimSpace(*patch.Provider)
	}
	if patch.Pinned != nil {
		cur.Pinned = *patch.Pinned
	}
	if patch.Archived != nil {
		cur.Archived = *patch.Archived
	}
	if patch.Tags != nil {
		cur.Tags = normalizeTags(*patch.Tags)
	}
	updatedAt := cur.UpdatedAt
	if touchUpdated {
		updatedAt = s.Now().UnixMilli()
	}
	_, err = s.DB.ExecContext(ctx, `UPDATE hermes_sessions SET title=?, hermes_session_id=?, model=?, provider=?, pinned=?, archived=?, tags_json=?, updated_at=? WHERE id=? AND profile_id=?`,
		cur.Title, cur.HermesSessionID, cur.Model, cur.Provider, b2i(cur.Pinned), b2i(cur.Archived), encodeTags(cur.Tags), updatedAt, sessionID, profileID)
	if err != nil {
		return LocalSession{}, err
	}
	return s.GetLocalSession(ctx, profileID, sessionID)
}

// DeleteLocalSession manually deletes a local session along with its messages and artifacts.
func (s *Service) DeleteLocalSession(ctx context.Context, profileID, sessionID string) error {
	s.runMu.Lock()
	defer s.runMu.Unlock()
	if run := s.sessionRuns[sessionID]; run != nil && run.scopeID == profileID {
		return ErrSessionRunning
	}
	res, err := s.DB.ExecContext(ctx, `DELETE FROM hermes_sessions WHERE id=? AND profile_id=?`, sessionID, profileID)
	if err != nil {
		return err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return ErrNotFound
	}
	return nil
}

// GetRetentionDays returns the configured stale-session auto-cleanup window in days (0 = disabled/manual only).
func (s *Service) GetRetentionDays(ctx context.Context) (int, error) {
	var raw string
	err := s.DB.QueryRowContext(ctx, `SELECT value FROM hermes_settings WHERE key=?`, retentionSettingKey).Scan(&raw)
	if errors.Is(err, sql.ErrNoRows) {
		return DefaultRetentionDays, nil
	}
	if err != nil {
		return DefaultRetentionDays, err
	}
	n, err := strconv.Atoi(strings.TrimSpace(raw))
	if err != nil || n < 0 {
		return DefaultRetentionDays, nil
	}
	return n, nil
}

// SetRetentionDays updates the stale-session auto-cleanup window in days (0 = never, or 7..3650).
func (s *Service) SetRetentionDays(ctx context.Context, days int) error {
	if days != 0 && (days < 7 || days > 3650) {
		return ErrBadConfig
	}
	now := s.Now().UnixMilli()
	_, err := s.DB.ExecContext(ctx, `INSERT INTO hermes_settings(key,value,updated_at) VALUES(?,?,?)
		ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at`,
		retentionSettingKey, strconv.Itoa(days), now)
	return err
}

// CountStaleSessions counts unpinned sessions older than days. Pinned sessions are never counted.
func (s *Service) CountStaleSessions(ctx context.Context, days int) (int, error) {
	if days <= 0 {
		return 0, nil
	}
	cutoff := s.Now().Add(-time.Duration(days) * 24 * time.Hour).UnixMilli()
	var n int
	err := s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM hermes_sessions WHERE pinned=0 AND updated_at < ?`, cutoff).Scan(&n)
	return n, err
}

// PruneStaleSessions removes unpinned sessions whose updated_at is older than days.
// Pinned sessions are ALWAYS preserved. If days <= 0, no sessions are deleted.
func (s *Service) PruneStaleSessions(ctx context.Context, days int) (int64, error) {
	if days <= 0 {
		return 0, nil
	}
	cutoff := s.Now().Add(-time.Duration(days) * 24 * time.Hour).UnixMilli()
	s.mu.Lock()
	defer s.mu.Unlock()
	res, err := s.DB.ExecContext(ctx, `DELETE FROM hermes_sessions WHERE pinned=0 AND updated_at < ?`, cutoff)
	if err != nil {
		return 0, err
	}
	n, _ := res.RowsAffected()
	return n, nil
}

// PruneConfiguredStaleSessions runs stale-session cleanup using the saved retention policy.
func (s *Service) PruneConfiguredStaleSessions(ctx context.Context) (int64, error) {
	days, err := s.GetRetentionDays(ctx)
	if err != nil || days <= 0 {
		return 0, err
	}
	return s.PruneStaleSessions(ctx, days)
}

func makeSnippet(text, query string) string {
	clean := strings.Join(strings.Fields(text), " ")
	if clean == "" {
		return ""
	}
	lower := strings.ToLower(clean)
	q := strings.ToLower(query)
	idx := strings.Index(lower, q)
	if idx < 0 {
		if len(clean) > 120 {
			return clean[:120] + "…"
		}
		return clean
	}
	start := idx - 40
	if start < 0 {
		start = 0
	}
	end := idx + len(q) + 80
	if end > len(clean) {
		end = len(clean)
	}
	out := clean[start:end]
	if start > 0 {
		out = "…" + out
	}
	if end < len(clean) {
		out += "…"
	}
	return out
}

// SearchLocalSessions performs a case-insensitive full-text search across session titles, tags,
// message contents, and artifact titles/contents for profileID.
func (s *Service) SearchLocalSessions(ctx context.Context, profileID, query string) ([]SearchHit, error) {
	if err := s.ensureScopeExists(ctx, profileID); err != nil {
		return nil, err
	}
	q := strings.TrimSpace(query)
	if q == "" {
		return []SearchHit{}, nil
	}
	like := "%" + strings.ReplaceAll(strings.ReplaceAll(strings.ToLower(q), "%", "\\%"), "_", "\\_") + "%"

	bySession := map[string]SearchHit{}
	order := []string{}
	record := func(hit SearchHit) {
		if _, exists := bySession[hit.SessionID]; !exists {
			bySession[hit.SessionID] = hit
			order = append(order, hit.SessionID)
		}
	}

	// 1) Session titles & tags
	if rows, err := s.DB.QueryContext(ctx, `SELECT id,title,pinned,archived,tags_json,updated_at
		FROM hermes_sessions
		WHERE profile_id=? AND (LOWER(title) LIKE ? ESCAPE '\' OR LOWER(tags_json) LIKE ? ESCAPE '\')
		ORDER BY pinned DESC, updated_at DESC LIMIT 40`, profileID, like, like); err == nil {
		for rows.Next() {
			var sid, title, tagsRaw string
			var pinned, archived int
			var updated int64
			if rows.Scan(&sid, &title, &pinned, &archived, &tagsRaw, &updated) == nil {
				tags := decodeTags(tagsRaw)
				snip := title
				if snip == "" && len(tags) > 0 {
					snip = "#" + strings.Join(tags, " #")
				}
				record(SearchHit{
					SessionID: sid, Title: title, MatchKind: "session",
					Snippet: makeSnippet(snip, q), Pinned: pinned != 0, Archived: archived != 0,
					Tags: tags, UpdatedAt: updated,
				})
			}
		}
		_ = rows.Close()
	}

	// 2) Artifacts (titles & contents)
	if rows, err := s.DB.QueryContext(ctx, `SELECT a.id,a.session_id,a.title,a.content,s.title,s.pinned,s.archived,s.tags_json,s.updated_at
		FROM hermes_artifacts a
		JOIN hermes_sessions s ON s.id = a.session_id
		WHERE a.profile_id=? AND (LOWER(a.title) LIKE ? ESCAPE '\' OR LOWER(a.content) LIKE ? ESCAPE '\')
		ORDER BY s.updated_at DESC, a.version DESC LIMIT 40`, profileID, like, like); err == nil {
		for rows.Next() {
			var aid, sid, atitle, acontent, stitle, tagsRaw string
			var pinned, archived int
			var updated int64
			if rows.Scan(&aid, &sid, &atitle, &acontent, &stitle, &pinned, &archived, &tagsRaw, &updated) == nil {
				src := acontent
				if strings.Contains(strings.ToLower(atitle), strings.ToLower(q)) {
					src = atitle + ": " + acontent
				}
				record(SearchHit{
					SessionID: sid, Title: stitle, MatchKind: "artifact",
					Snippet: makeSnippet(src, q), ArtifactID: aid,
					Pinned: pinned != 0, Archived: archived != 0,
					Tags: decodeTags(tagsRaw), UpdatedAt: updated,
				})
			}
		}
		_ = rows.Close()
	}

	// 3) Messages (contents)
	if rows, err := s.DB.QueryContext(ctx, `SELECT m.session_id,m.content,s.title,s.pinned,s.archived,s.tags_json,s.updated_at
		FROM hermes_messages m
		JOIN hermes_sessions s ON s.id = m.session_id
		WHERE s.profile_id=? AND LOWER(m.content) LIKE ? ESCAPE '\'
		ORDER BY s.updated_at DESC, m.seq DESC LIMIT 60`, profileID, like); err == nil {
		for rows.Next() {
			var sid, content, stitle, tagsRaw string
			var pinned, archived int
			var updated int64
			if rows.Scan(&sid, &content, &stitle, &pinned, &archived, &tagsRaw, &updated) == nil {
				record(SearchHit{
					SessionID: sid, Title: stitle, MatchKind: "message",
					Snippet: makeSnippet(content, q),
					Pinned:  pinned != 0, Archived: archived != 0,
					Tags: decodeTags(tagsRaw), UpdatedAt: updated,
				})
			}
		}
		_ = rows.Close()
	}

	out := make([]SearchHit, 0, len(order))
	for _, sid := range order {
		out = append(out, bySession[sid])
	}
	return out, nil
}

// ListLocalMessages returns all stored messages in a session in chronological order.
func (s *Service) ListLocalMessages(ctx context.Context, profileID, sessionID string) ([]StoredMessage, error) {
	if _, err := s.GetLocalSession(ctx, profileID, sessionID); err != nil {
		return nil, err
	}
	rows, err := s.DB.QueryContext(ctx, `SELECT id,session_id,role,content,reasoning,attachments_json,tools_json,usage_json,runtime_json,finish_reason,error_code,error_text,seq,created_at
		FROM hermes_messages WHERE session_id=? ORDER BY seq ASC, created_at ASC`, sessionID)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []StoredMessage{}
	for rows.Next() {
		var m StoredMessage
		var att, tools, usage, rt string
		if err := rows.Scan(&m.ID, &m.SessionID, &m.Role, &m.Content, &m.Reasoning, &att, &tools, &usage, &rt, &m.FinishReason, &m.ErrorCode, &m.Error, &m.Seq, &m.CreatedAt); err != nil {
			return nil, err
		}
		if att != "" && att != "[]" {
			m.Attachments = json.RawMessage(att)
		}
		if tools != "" && tools != "[]" {
			m.Tools = json.RawMessage(tools)
		}
		if usage != "" {
			m.Usage = json.RawMessage(usage)
		}
		if rt != "" {
			m.Runtime = json.RawMessage(rt)
		}
		out = append(out, m)
	}
	return out, rows.Err()
}

// SaveLocalMessage inserts or updates a message inside a session and updates session counts/timestamp.
func (s *Service) SaveLocalMessage(ctx context.Context, profileID, sessionID string, m StoredMessage) (StoredMessage, error) {
	sess, err := s.GetLocalSession(ctx, profileID, sessionID)
	if err != nil {
		return StoredMessage{}, err
	}
	if m.Role != "user" && m.Role != "assistant" {
		return StoredMessage{}, ErrBadConfig
	}
	if strings.TrimSpace(m.ID) == "" {
		m.ID = uuid.NewString()
	}
	if m.CreatedAt <= 0 {
		m.CreatedAt = s.Now().UnixMilli()
	}
	attJSON := "[]"
	if len(m.Attachments) > 0 && json.Valid(m.Attachments) {
		attJSON = string(m.Attachments)
	}
	toolsJSON := "[]"
	if len(m.Tools) > 0 && json.Valid(m.Tools) {
		toolsJSON = string(m.Tools)
	}
	usageJSON := ""
	if len(m.Usage) > 0 && json.Valid(m.Usage) {
		usageJSON = string(m.Usage)
	}
	rtJSON := ""
	if len(m.Runtime) > 0 && json.Valid(m.Runtime) {
		rtJSON = string(m.Runtime)
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	tx, err := s.DB.BeginTx(ctx, nil)
	if err != nil {
		return StoredMessage{}, err
	}
	defer func() { _ = tx.Rollback() }()

	var existingSeq int
	err = tx.QueryRowContext(ctx, `SELECT seq FROM hermes_messages WHERE id=? AND session_id=?`, m.ID, sessionID).Scan(&existingSeq)
	if errors.Is(err, sql.ErrNoRows) {
		var maxSeq int
		_ = tx.QueryRowContext(ctx, `SELECT COALESCE(MAX(seq), 0) FROM hermes_messages WHERE session_id=?`, sessionID).Scan(&maxSeq)
		m.Seq = maxSeq + 1
		_, err = tx.ExecContext(ctx, `INSERT INTO hermes_messages(id,session_id,role,content,reasoning,attachments_json,tools_json,usage_json,runtime_json,finish_reason,error_code,error_text,seq,created_at)
			VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)`,
			m.ID, sessionID, m.Role, m.Content, m.Reasoning, attJSON, toolsJSON, usageJSON, rtJSON, m.FinishReason, m.ErrorCode, m.Error, m.Seq, m.CreatedAt)
	} else if err == nil {
		m.Seq = existingSeq
		_, err = tx.ExecContext(ctx, `UPDATE hermes_messages SET content=?, reasoning=?, attachments_json=?, tools_json=?, usage_json=?, runtime_json=?, finish_reason=?, error_code=?, error_text=? WHERE id=? AND session_id=?`,
			m.Content, m.Reasoning, attJSON, toolsJSON, usageJSON, rtJSON, m.FinishReason, m.ErrorCode, m.Error, m.ID, sessionID)
	}
	if err != nil {
		return StoredMessage{}, err
	}

	var count int
	_ = tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM hermes_messages WHERE session_id=?`, sessionID).Scan(&count)

	title := sess.Title
	if title == "" && m.Role == "user" {
		firstLine := strings.TrimSpace(strings.Split(m.Content, "\n")[0])
		if len(firstLine) > 80 {
			firstLine = strings.TrimSpace(firstLine[:80]) + "…"
		}
		if firstLine != "" {
			title = firstLine
		}
	}
	now := s.Now().UnixMilli()
	if _, err := tx.ExecContext(ctx, `UPDATE hermes_sessions SET title=?, message_count=?, updated_at=? WHERE id=?`, title, count, now, sessionID); err != nil {
		return StoredMessage{}, err
	}
	if err := tx.Commit(); err != nil {
		return StoredMessage{}, err
	}
	m.SessionID = sessionID
	return m, nil
}

// TruncateLocalMessages removes messages starting at (if inclusive) or strictly after fromMessageID.
// Used when the user edits an earlier prompt and re-runs the conversation from that point.
func (s *Service) TruncateLocalMessages(ctx context.Context, profileID, sessionID, fromMessageID string, inclusive bool) error {
	s.runMu.Lock()
	defer s.runMu.Unlock()
	if run := s.sessionRuns[sessionID]; run != nil && run.scopeID == profileID {
		return ErrSessionRunning
	}
	if _, err := s.GetLocalSession(ctx, profileID, sessionID); err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	tx, err := s.DB.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()

	var targetSeq int
	err = tx.QueryRowContext(ctx, `SELECT seq FROM hermes_messages WHERE id=? AND session_id=?`, fromMessageID, sessionID).Scan(&targetSeq)
	if errors.Is(err, sql.ErrNoRows) {
		return ErrNotFound
	}
	if err != nil {
		return err
	}
	if inclusive {
		_, err = tx.ExecContext(ctx, `DELETE FROM hermes_messages WHERE session_id=? AND seq >= ?`, sessionID, targetSeq)
	} else {
		_, err = tx.ExecContext(ctx, `DELETE FROM hermes_messages WHERE session_id=? AND seq > ?`, sessionID, targetSeq)
	}
	if err != nil {
		return err
	}
	var count int
	_ = tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM hermes_messages WHERE session_id=?`, sessionID).Scan(&count)
	now := s.Now().UnixMilli()
	// Clear hermes_session_id so the next turn re-sends the edited conversation cleanly.
	if _, err := tx.ExecContext(ctx, `UPDATE hermes_sessions SET hermes_session_id='', message_count=?, updated_at=? WHERE id=?`, count, now, sessionID); err != nil {
		return err
	}
	return tx.Commit()
}

// ForkLocalSession branches a local session into a new session containing messages up to upToMessageID
// (or all messages if empty) along with any artifacts linked to copied messages (or manual artifacts).
func (s *Service) ForkLocalSession(ctx context.Context, profileID, sessionID, upToMessageID, title string) (LocalSession, error) {
	orig, err := s.GetLocalSession(ctx, profileID, sessionID)
	if err != nil {
		return LocalSession{}, err
	}
	msgs, err := s.ListLocalMessages(ctx, profileID, sessionID)
	if err != nil {
		return LocalSession{}, err
	}
	arts, err := s.ListArtifacts(ctx, profileID, sessionID)
	if err != nil {
		return LocalSession{}, err
	}

	copied := make([]StoredMessage, 0, len(msgs))
	keptMsgIDs := map[string]bool{}
	foundCut := upToMessageID == ""
	for _, m := range msgs {
		copied = append(copied, m)
		keptMsgIDs[m.ID] = true
		if upToMessageID != "" && m.ID == upToMessageID {
			foundCut = true
			break
		}
	}
	if !foundCut {
		return LocalSession{}, ErrNotFound
	}

	newTitle := strings.TrimSpace(title)
	if newTitle == "" {
		base := orig.Title
		if base == "" {
			base = "Branch"
		}
		newTitle = base + " (branch)"
	}
	if len(newTitle) > 200 {
		newTitle = newTitle[:200]
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	tx, err := s.DB.BeginTx(ctx, nil)
	if err != nil {
		return LocalSession{}, err
	}
	defer func() { _ = tx.Rollback() }()

	now := s.Now().UnixMilli()
	newSessID := uuid.NewString()
	if _, err := tx.ExecContext(ctx, `INSERT INTO hermes_sessions(id,profile_id,hermes_session_id,title,source,model,provider,pinned,archived,tags_json,message_count,artifact_count,created_at,updated_at)
		VALUES(?,?,'',?,?,?,?,0,0,?,?,0,?,?)`,
		newSessID, profileID, newTitle, "nyxholm", orig.Model, orig.Provider, encodeTags(orig.Tags), len(copied), now, now); err != nil {
		return LocalSession{}, err
	}

	msgIDMap := map[string]string{}
	for idx, m := range copied {
		newMsgID := uuid.NewString()
		msgIDMap[m.ID] = newMsgID
		attJSON := "[]"
		if len(m.Attachments) > 0 {
			attJSON = string(m.Attachments)
		}
		toolsJSON := "[]"
		if len(m.Tools) > 0 {
			toolsJSON = string(m.Tools)
		}
		if _, err := tx.ExecContext(ctx, `INSERT INTO hermes_messages(id,session_id,role,content,reasoning,attachments_json,tools_json,usage_json,runtime_json,finish_reason,error_code,error_text,seq,created_at)
			VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)`,
			newMsgID, newSessID, m.Role, m.Content, m.Reasoning, attJSON, toolsJSON, string(m.Usage), string(m.Runtime), m.FinishReason, m.ErrorCode, m.Error, idx+1, m.CreatedAt); err != nil {
			return LocalSession{}, err
		}
	}

	// Copy artifacts belonging to kept messages (or unlinked manual artifacts) in version order.
	distinct := map[string]bool{}
	for i := len(arts) - 1; i >= 0; i-- {
		a := arts[i]
		if a.MessageID != "" && !keptMsgIDs[a.MessageID] {
			continue
		}
		mappedMsg := msgIDMap[a.MessageID]
		if _, err := tx.ExecContext(ctx, `INSERT INTO hermes_artifacts(id,session_id,profile_id,message_id,identifier,title,kind,language,content,version,created_at,updated_at)
			VALUES(?,?,?,?,?,?,?,?,?,?,?,?)`,
			uuid.NewString(), newSessID, profileID, mappedMsg, a.Identifier, a.Title, a.Kind, a.Language, a.Content, a.Version, a.CreatedAt, a.UpdatedAt); err != nil {
			return LocalSession{}, err
		}
		distinct[a.Identifier] = true
	}
	if _, err := tx.ExecContext(ctx, `UPDATE hermes_sessions SET artifact_count=? WHERE id=?`, len(distinct), newSessID); err != nil {
		return LocalSession{}, err
	}
	if err := tx.Commit(); err != nil {
		return LocalSession{}, err
	}
	return s.GetLocalSession(ctx, profileID, newSessID)
}

// ListArtifacts returns all artifacts created inside a session (ordered by most recently updated).
func (s *Service) ListArtifacts(ctx context.Context, profileID, sessionID string) ([]Artifact, error) {
	if _, err := s.GetLocalSession(ctx, profileID, sessionID); err != nil {
		return nil, err
	}
	rows, err := s.DB.QueryContext(ctx, `SELECT id,session_id,profile_id,message_id,identifier,title,kind,language,content,version,created_at,updated_at
		FROM hermes_artifacts WHERE session_id=? AND profile_id=? ORDER BY updated_at DESC, version DESC`, sessionID, profileID)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []Artifact{}
	for rows.Next() {
		var a Artifact
		if err := rows.Scan(&a.ID, &a.SessionID, &a.ProfileID, &a.MessageID, &a.Identifier, &a.Title, &a.Kind, &a.Language, &a.Content, &a.Version, &a.CreatedAt, &a.UpdatedAt); err != nil {
			return nil, err
		}
		out = append(out, a)
	}
	return out, rows.Err()
}

// SaveArtifact creates a new artifact (or bumps its version when the same identifier already exists in the session).
// If the latest version of that identifier already has identical content, returns the existing row (idempotent).
func (s *Service) SaveArtifact(ctx context.Context, profileID, sessionID string, in Artifact) (Artifact, error) {
	if _, err := s.GetLocalSession(ctx, profileID, sessionID); err != nil {
		return Artifact{}, err
	}
	in.Title = strings.TrimSpace(in.Title)
	in.Identifier = strings.TrimSpace(strings.ToLower(in.Identifier))
	in.Kind = strings.TrimSpace(strings.ToLower(in.Kind))
	in.Language = strings.TrimSpace(strings.ToLower(in.Language))
	if in.Title == "" || len(in.Title) > 200 || strings.TrimSpace(in.Content) == "" {
		return Artifact{}, ErrBadConfig
	}
	if in.Identifier == "" {
		in.Identifier = "artifact-" + uuid.NewString()[:8]
	}
	if len(in.Identifier) > 100 {
		in.Identifier = in.Identifier[:100]
	}
	if in.Kind == "" {
		in.Kind = "markdown"
	}
	if !artifactKindOK[in.Kind] {
		in.Kind = "text"
	}
	if len(in.Language) > 40 {
		in.Language = in.Language[:40]
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	tx, err := s.DB.BeginTx(ctx, nil)
	if err != nil {
		return Artifact{}, err
	}
	defer func() { _ = tx.Rollback() }()

	var latest Artifact
	err = tx.QueryRowContext(ctx, `SELECT id,session_id,profile_id,message_id,identifier,title,kind,language,content,version,created_at,updated_at
		FROM hermes_artifacts WHERE session_id=? AND identifier=? ORDER BY version DESC LIMIT 1`, sessionID, in.Identifier).
		Scan(&latest.ID, &latest.SessionID, &latest.ProfileID, &latest.MessageID, &latest.Identifier, &latest.Title, &latest.Kind, &latest.Language, &latest.Content, &latest.Version, &latest.CreatedAt, &latest.UpdatedAt)
	if err == nil {
		if latest.Content == in.Content && latest.Title == in.Title && latest.Kind == in.Kind && latest.Language == in.Language {
			return latest, nil
		}
		in.Version = latest.Version + 1
	} else if errors.Is(err, sql.ErrNoRows) {
		in.Version = 1
	} else {
		return Artifact{}, err
	}

	now := s.Now().UnixMilli()
	in.ID = uuid.NewString()
	in.SessionID = sessionID
	in.ProfileID = profileID
	in.CreatedAt = now
	in.UpdatedAt = now

	if _, err := tx.ExecContext(ctx, `INSERT INTO hermes_artifacts(id,session_id,profile_id,message_id,identifier,title,kind,language,content,version,created_at,updated_at)
		VALUES(?,?,?,?,?,?,?,?,?,?,?,?)`,
		in.ID, in.SessionID, in.ProfileID, strings.TrimSpace(in.MessageID), in.Identifier, in.Title, in.Kind, in.Language, in.Content, in.Version, in.CreatedAt, in.UpdatedAt); err != nil {
		return Artifact{}, err
	}

	var distinctCount int
	_ = tx.QueryRowContext(ctx, `SELECT COUNT(DISTINCT identifier) FROM hermes_artifacts WHERE session_id=?`, sessionID).Scan(&distinctCount)
	if _, err := tx.ExecContext(ctx, `UPDATE hermes_sessions SET artifact_count=?, updated_at=? WHERE id=?`, distinctCount, now, sessionID); err != nil {
		return Artifact{}, err
	}
	if err := tx.Commit(); err != nil {
		return Artifact{}, err
	}
	return in, nil
}

// DeleteArtifact manually deletes a single artifact version from a session.
func (s *Service) DeleteArtifact(ctx context.Context, profileID, sessionID, artifactID string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	res, err := s.DB.ExecContext(ctx, `DELETE FROM hermes_artifacts WHERE id=? AND session_id=? AND profile_id=?`, artifactID, sessionID, profileID)
	if err != nil {
		return err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return ErrNotFound
	}
	var distinctCount int
	_ = s.DB.QueryRowContext(ctx, `SELECT COUNT(DISTINCT identifier) FROM hermes_artifacts WHERE session_id=?`, sessionID).Scan(&distinctCount)
	_, _ = s.DB.ExecContext(ctx, `UPDATE hermes_sessions SET artifact_count=? WHERE id=?`, distinctCount, sessionID)
	return nil
}

// ListPresets returns all quick-prompt presets saved for profileID.
func (s *Service) ListPresets(ctx context.Context, profileID string) ([]Preset, error) {
	if err := s.ensureScopeExists(ctx, profileID); err != nil {
		return nil, err
	}
	rows, err := s.DB.QueryContext(ctx, `SELECT id,profile_id,title,prompt,position,created_at
		FROM hermes_presets WHERE profile_id=? ORDER BY position ASC, created_at ASC`, profileID)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []Preset{}
	for rows.Next() {
		var p Preset
		if err := rows.Scan(&p.ID, &p.ProfileID, &p.Title, &p.Prompt, &p.Position, &p.CreatedAt); err != nil {
			return nil, err
		}
		out = append(out, p)
	}
	return out, rows.Err()
}

// SavePreset creates a new quick-prompt preset for profileID.
func (s *Service) SavePreset(ctx context.Context, profileID, title, prompt string) (Preset, error) {
	if err := s.ensureScopeExists(ctx, profileID); err != nil {
		return Preset{}, err
	}
	title = strings.TrimSpace(title)
	prompt = strings.TrimSpace(prompt)
	if title == "" || len(title) > 80 || prompt == "" || len(prompt) > 4000 {
		return Preset{}, ErrBadConfig
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	var count int
	_ = s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM hermes_presets WHERE profile_id=?`, profileID).Scan(&count)
	if count >= maxPresetsPerProf {
		return Preset{}, ErrBadConfig
	}
	p := Preset{
		ID:        uuid.NewString(),
		ProfileID: profileID,
		Title:     title,
		Prompt:    prompt,
		Position:  count,
		CreatedAt: s.Now().UnixMilli(),
	}
	if _, err := s.DB.ExecContext(ctx, `INSERT INTO hermes_presets(id,profile_id,title,prompt,position,created_at) VALUES(?,?,?,?,?,?)`,
		p.ID, p.ProfileID, p.Title, p.Prompt, p.Position, p.CreatedAt); err != nil {
		return Preset{}, err
	}
	return p, nil
}

// DeletePreset removes one quick-prompt preset from profileID.
func (s *Service) DeletePreset(ctx context.Context, profileID, presetID string) error {
	res, err := s.DB.ExecContext(ctx, `DELETE FROM hermes_presets WHERE id=? AND profile_id=?`, presetID, profileID)
	if err != nil {
		return err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return ErrNotFound
	}
	return nil
}
