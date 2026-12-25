// Package hermesx connects Nyxholm to one or more Nous Research Hermes Agent API Server profiles
// (single multiplexed gateway via /p/<slug>/... or separate standalone gateways).
//
// Each profile's API_SERVER_KEY is envelope-encrypted with the server KEK (AAD "hermes:<id>")
// and never leaves the gateway. Only an allowlisted set of Hermes API routes is exposed to the browser.
package hermesx

import (
	"bufio"
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime"
	"net/http"
	"net/url"
	"path"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/google/uuid"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
)

// Errors returned by Service.
var (
	ErrNotFound   = errors.New("hermesx: profile not found")
	ErrBadConfig  = errors.New("hermesx: invalid profile settings")
	ErrRejected   = errors.New("hermesx: hermes rejected the API key")
	ErrUpstream   = errors.New("hermesx: hermes agent unavailable")
	ErrNotAllowed = errors.New("hermesx: route is not allowed")
)

const (
	maxProfiles  = 24
	maxProxyRead = 16 << 20
	maxBodyBytes = 24 << 20
)

var (
	slugRe  = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$`)
	colorOK = map[string]bool{"slate": true, "violet": true, "teal": true, "pink": true, "sky": true, "lime": true}
	effOK   = map[string]bool{"": true, "off": true, "minimal": true, "low": true, "medium": true, "high": true, "xhigh": true}
	tierOK  = map[string]bool{"": true, "normal": true, "fast": true, "ultrafast": true}
)

// Profile is a stored Hermes Agent profile without its API key.
type Profile struct {
	ID              string   `json:"id"`
	Name            string   `json:"name"`
	Slug            string   `json:"slug"`
	Description     string   `json:"description"`
	Color           string   `json:"color"`
	BaseURL         string   `json:"baseUrl"`
	AllowPrivate    bool     `json:"allowPrivate"`
	DefaultProvider string   `json:"defaultProvider"`
	DefaultModel    string   `json:"defaultModel"`
	ReasoningEffort string   `json:"reasoningEffort"`
	ServiceTier     string   `json:"serviceTier"`
	SystemPrompt    string   `json:"systemPrompt"`
	Modules         []string `json:"modules"`
	IsDefault       bool     `json:"isDefault"`
	Position        int      `json:"position"`
	CreatedAt       int64    `json:"createdAt"`
}

// Spec is a profile submitted by the user for create or update.
type Spec struct {
	ID              string   `json:"id,omitempty"`
	Name            string   `json:"name"`
	Slug            string   `json:"slug"`
	Description     string   `json:"description"`
	Color           string   `json:"color"`
	BaseURL         string   `json:"baseUrl"`
	APIKey          string   `json:"apiKey"` // empty on update = keep existing key
	AllowPrivate    bool     `json:"allowPrivate"`
	DefaultProvider string   `json:"defaultProvider"`
	DefaultModel    string   `json:"defaultModel"`
	ReasoningEffort string   `json:"reasoningEffort"`
	ServiceTier     string   `json:"serviceTier"`
	SystemPrompt    string   `json:"systemPrompt"`
	Modules         []string `json:"modules,omitempty"`
	IsDefault       bool     `json:"isDefault"`
}

// TestResult describes a Hermes API server connectivity and capability probe.
type TestResult struct {
	OK           bool           `json:"ok"`
	LatencyMs    int            `json:"latencyMs"`
	Model        string         `json:"model,omitempty"`
	Models       []string       `json:"models,omitempty"`
	Capabilities map[string]any `json:"capabilities,omitempty"`
	Health       map[string]any `json:"health,omitempty"`
	Error        string         `json:"error,omitempty"`
}

type record struct {
	Profile
	key string
}

// Service manages Hermes Agent profiles and proxies authenticated requests.
type Service struct {
	DB             *sql.DB
	Env            *crypto.Envelope
	Public         *http.Client // public https instances (timeout: 0 for streaming, request ctx bounds metadata calls)
	Priv           *http.Client // self-hosted private/loopback/http instances (owner step-up gated)
	Now            func() time.Time
	Modules        ModuleBridge // optional Nyxholm module bridge for scoped full access & actions
	OnModuleAction func(ctx context.Context, profileID string, req ModuleActionRequest, res ModuleActionResult, err error)

	mu sync.Mutex

	// WorkerContext is the gateway lifetime, independent of browser requests.
	WorkerContext context.Context
	runMu         sync.Mutex
	sessionRuns   map[string]*sessionRun

	actionMu      sync.Mutex
	recentActions map[string][]recentModuleAction
}

// New constructs a Hermes Agent service.
func New(db *sql.DB, env *crypto.Envelope, pub, priv *http.Client) *Service {
	noRedirects := func(client *http.Client) *http.Client {
		if client == nil {
			return nil
		}
		copy := *client
		copy.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
		return &copy
	}
	return &Service{DB: db, Env: env, Public: noRedirects(pub), Priv: noRedirects(priv), Now: time.Now, WorkerContext: context.Background(), sessionRuns: make(map[string]*sessionRun), recentActions: make(map[string][]recentModuleAction)}
}

func aad(id string) []byte { return []byte("hermes:" + id) }

func b2i(b bool) int {
	if b {
		return 1
	}
	return 0
}

// NormalizeBaseURL validates a Hermes API server base URL and strips trailing slashes and accidental `/v1` suffix.
func NormalizeBaseURL(raw string, allowPrivate bool) (string, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" || len(raw) > 300 {
		return "", ErrBadConfig
	}
	u, err := url.Parse(raw)
	if err != nil || u.Hostname() == "" || u.User != nil || u.ForceQuery || u.RawQuery != "" || u.Fragment != "" || u.RawPath != "" {
		return "", ErrBadConfig
	}
	if u.Scheme != "https" && !(u.Scheme == "http" && allowPrivate) {
		return "", ErrBadConfig
	}
	p := strings.TrimRight(u.Path, "/")
	p = strings.TrimSuffix(p, "/v1")
	if p != "" && path.Clean(p) != p {
		return "", ErrBadConfig
	}
	u.Path = p
	return strings.TrimRight(u.String(), "/"), nil
}

func profileSlug(baseURL, slug string) (string, error) {
	u, err := url.Parse(baseURL)
	if err != nil || (slug != "" && !slugRe.MatchString(slug)) {
		return "", ErrBadConfig
	}
	parts := strings.Split(strings.Trim(u.Path, "/"), "/")
	if n := len(parts); n >= 2 && parts[n-2] == "p" {
		embedded := parts[n-1]
		if !slugRe.MatchString(embedded) || (slug != "" && slug != embedded) {
			return "", ErrBadConfig
		}
		return embedded, nil
	}
	return slug, nil
}

// EndpointURL builds the full target URL for a Hermes profile and API path.
// When slug is set (and not "default") and baseURL does not already end with /p/<slug>,
// the multiplexed Hermes route prefix /p/<slug> is inserted.
func EndpointURL(baseURL, slug, apiPath, rawQuery string) string {
	base := strings.TrimRight(baseURL, "/")
	slug = strings.TrimSpace(slug)
	if slug != "" && slug != "default" {
		prefix := "/p/" + url.PathEscape(slug)
		if !strings.HasSuffix(base, prefix) {
			base += prefix
		}
	}
	if !strings.HasPrefix(apiPath, "/") {
		apiPath = "/" + apiPath
	}
	full := base + apiPath
	if rawQuery != "" {
		full += "?" + rawQuery
	}
	return full
}

func validateSpec(sp *Spec, creating bool) error {
	sp.Name = strings.TrimSpace(sp.Name)
	sp.Slug = strings.TrimSpace(sp.Slug)
	sp.Description = strings.TrimSpace(sp.Description)
	sp.Color = strings.TrimSpace(strings.ToLower(sp.Color))
	sp.DefaultProvider = strings.TrimSpace(sp.DefaultProvider)
	sp.DefaultModel = strings.TrimSpace(sp.DefaultModel)
	sp.ReasoningEffort = strings.TrimSpace(strings.ToLower(sp.ReasoningEffort))
	sp.ServiceTier = strings.TrimSpace(strings.ToLower(sp.ServiceTier))
	sp.SystemPrompt = strings.TrimSpace(sp.SystemPrompt)
	sp.APIKey = strings.TrimSpace(sp.APIKey)

	if sp.Name == "" || len(sp.Name) > 80 {
		return ErrBadConfig
	}
	if len(sp.Description) > 240 || len(sp.DefaultProvider) > 80 || len(sp.DefaultModel) > 160 || len(sp.SystemPrompt) > 16000 {
		return ErrBadConfig
	}
	if sp.Color == "" {
		sp.Color = "sky"
	}
	if !colorOK[sp.Color] || !effOK[sp.ReasoningEffort] || !tierOK[sp.ServiceTier] {
		return ErrBadConfig
	}
	norm, err := NormalizeBaseURL(sp.BaseURL, sp.AllowPrivate)
	if err != nil {
		return err
	}
	sp.BaseURL = norm
	sp.Slug, err = profileSlug(norm, sp.Slug)
	if err != nil {
		return err
	}
	if creating && (len(sp.APIKey) < 2 || len(sp.APIKey) > 512) {
		return ErrBadConfig
	}
	if !creating && sp.APIKey != "" && (len(sp.APIKey) < 2 || len(sp.APIKey) > 512) {
		return ErrBadConfig
	}
	return nil
}

func (s *Service) client(allowPrivate bool) *http.Client {
	if allowPrivate && s.Priv != nil {
		return s.Priv
	}
	return s.Public
}

// List returns all configured profiles without API keys, ordered by default/position/creation.
func (s *Service) List(ctx context.Context) ([]Profile, error) {
	recs, err := s.load(ctx, "", false)
	if err != nil {
		return nil, err
	}
	out := make([]Profile, 0, len(recs))
	for _, r := range recs {
		out = append(out, r.Profile)
	}
	return out, nil
}

// Get returns one profile without its API key.
func (s *Service) Get(ctx context.Context, id string) (Profile, error) {
	recs, err := s.load(ctx, id, false)
	if err != nil {
		return Profile{}, err
	}
	if len(recs) == 0 {
		return Profile{}, ErrNotFound
	}
	return recs[0].Profile, nil
}

func (s *Service) loadOne(ctx context.Context, id string) (record, error) {
	recs, err := s.load(ctx, id, true)
	if err != nil {
		return record{}, err
	}
	if len(recs) == 0 {
		return record{}, ErrNotFound
	}
	return recs[0], nil
}

func (s *Service) load(ctx context.Context, id string, withKey bool) ([]record, error) {
	q := `SELECT id,name,slug,description,color,base_url,enc_key,allow_private,default_provider,default_model,reasoning_effort,service_tier,system_prompt,modules_json,is_default,position,created_at FROM hermes_profiles`
	var args []any
	if id != "" {
		q += ` WHERE id=?`
		args = append(args, id)
	}
	q += ` ORDER BY is_default DESC, position ASC, created_at ASC`
	rows, err := s.DB.QueryContext(ctx, q, args...)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []record{}
	for rows.Next() {
		var r record
		var enc []byte
		var modJSON string
		var ap, def int
		if err := rows.Scan(
			&r.ID, &r.Name, &r.Slug, &r.Description, &r.Color, &r.BaseURL, &enc, &ap,
			&r.DefaultProvider, &r.DefaultModel, &r.ReasoningEffort, &r.ServiceTier, &r.SystemPrompt,
			&modJSON, &def, &r.Position, &r.CreatedAt,
		); err != nil {
			return nil, err
		}
		r.AllowPrivate = ap == 1
		r.IsDefault = def == 1
		r.Modules = decodeModulesJSON(modJSON)
		if withKey {
			k, err := s.Env.Open(enc, aad(r.ID))
			if err != nil {
				return nil, err
			}
			r.key = string(k)
		}
		out = append(out, r)
	}
	return out, rows.Err()
}

// Save creates or updates a Hermes profile and returns its stored view.
func (s *Service) Save(ctx context.Context, sp Spec) (Profile, error) {
	creating := sp.ID == ""
	if err := validateSpec(&sp, creating); err != nil {
		return Profile{}, err
	}
	var normMods []string
	if sp.Modules != nil {
		var err error
		normMods, err = NormalizeModules(sp.Modules)
		if err != nil {
			return Profile{}, err
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()

	tx, err := s.DB.BeginTx(ctx, nil)
	if err != nil {
		return Profile{}, err
	}
	defer func() { _ = tx.Rollback() }()

	if creating {
		var n int
		if err := tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM hermes_profiles`).Scan(&n); err != nil {
			return Profile{}, err
		}
		if n >= maxProfiles {
			return Profile{}, ErrBadConfig
		}
		if n == 0 {
			sp.IsDefault = true
		}
		if sp.IsDefault {
			if _, err := tx.ExecContext(ctx, `UPDATE hermes_profiles SET is_default=0`); err != nil {
				return Profile{}, err
			}
		}
		sp.ID = uuid.NewString()
		enc, err := s.Env.Seal([]byte(sp.APIKey), aad(sp.ID))
		if err != nil {
			return Profile{}, err
		}
		now := s.Now().Unix()
		_, err = tx.ExecContext(ctx, `INSERT INTO hermes_profiles(
			id,name,slug,description,color,base_url,enc_key,allow_private,
			default_provider,default_model,reasoning_effort,service_tier,system_prompt,modules_json,
			is_default,position,created_at
		) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`,
			sp.ID, sp.Name, sp.Slug, sp.Description, sp.Color, sp.BaseURL, enc, b2i(sp.AllowPrivate),
			sp.DefaultProvider, sp.DefaultModel, sp.ReasoningEffort, sp.ServiceTier, sp.SystemPrompt, encodeModulesJSON(normMods),
			b2i(sp.IsDefault), n, now,
		)
		if err != nil {
			return Profile{}, err
		}
		if err := tx.Commit(); err != nil {
			return Profile{}, err
		}
		return s.Get(ctx, sp.ID)
	}

	if sp.IsDefault {
		if _, err := tx.ExecContext(ctx, `UPDATE hermes_profiles SET is_default=0 WHERE id<>?`, sp.ID); err != nil {
			return Profile{}, err
		}
	}
	res, err := tx.ExecContext(ctx, `UPDATE hermes_profiles SET
		name=?, slug=?, description=?, color=?, base_url=?, allow_private=?,
		default_provider=?, default_model=?, reasoning_effort=?, service_tier=?, system_prompt=?, is_default=?
		WHERE id=?`,
		sp.Name, sp.Slug, sp.Description, sp.Color, sp.BaseURL, b2i(sp.AllowPrivate),
		sp.DefaultProvider, sp.DefaultModel, sp.ReasoningEffort, sp.ServiceTier, sp.SystemPrompt, b2i(sp.IsDefault), sp.ID,
	)
	if err != nil {
		return Profile{}, err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return Profile{}, ErrNotFound
	}
	if sp.Modules != nil {
		if _, err := tx.ExecContext(ctx, `UPDATE hermes_profiles SET modules_json=? WHERE id=?`, encodeModulesJSON(normMods), sp.ID); err != nil {
			return Profile{}, err
		}
	}
	if sp.APIKey != "" {
		enc, err := s.Env.Seal([]byte(sp.APIKey), aad(sp.ID))
		if err != nil {
			return Profile{}, err
		}
		if _, err := tx.ExecContext(ctx, `UPDATE hermes_profiles SET enc_key=? WHERE id=?`, enc, sp.ID); err != nil {
			return Profile{}, err
		}
	}
	if err := tx.Commit(); err != nil {
		return Profile{}, err
	}
	return s.Get(ctx, sp.ID)
}

// Delete removes a Hermes profile. If it was the default, promotes the next profile if one exists.
func (s *Service) Delete(ctx context.Context, id string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	res, err := s.DB.ExecContext(ctx, `DELETE FROM hermes_profiles WHERE id=?`, id)
	if err != nil {
		return err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return ErrNotFound
	}
	var defCount int
	if err := s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM hermes_profiles WHERE is_default=1`).Scan(&defCount); err == nil && defCount == 0 {
		_, _ = s.DB.ExecContext(ctx, `UPDATE hermes_profiles SET is_default=1 WHERE id=(SELECT id FROM hermes_profiles ORDER BY position ASC, created_at ASC LIMIT 1)`)
	}
	return nil
}

// UpdateDefaults updates a profile's non-secret runtime defaults (model, provider, reasoning, tier, system prompt).
func (s *Service) UpdateDefaults(ctx context.Context, id, provider, model, reasoningEffort, serviceTier, systemPrompt string) (Profile, error) {
	provider = strings.TrimSpace(provider)
	model = strings.TrimSpace(model)
	reasoningEffort = strings.TrimSpace(strings.ToLower(reasoningEffort))
	serviceTier = strings.TrimSpace(strings.ToLower(serviceTier))
	systemPrompt = strings.TrimSpace(systemPrompt)
	if len(provider) > 80 || len(model) > 160 || len(systemPrompt) > 16000 || !effOK[reasoningEffort] || !tierOK[serviceTier] {
		return Profile{}, ErrBadConfig
	}
	res, err := s.DB.ExecContext(ctx, `UPDATE hermes_profiles SET default_provider=?, default_model=?, reasoning_effort=?, service_tier=?, system_prompt=? WHERE id=?`,
		provider, model, reasoningEffort, serviceTier, systemPrompt, id)
	if err != nil {
		return Profile{}, err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return Profile{}, ErrNotFound
	}
	return s.Get(ctx, id)
}

// AllProfilesGroupID is the reserved scope ID for the built-in All-Profiles Hermes Group.
// All Hermes profiles created by the user are automatically members of this group.
const (
	AllProfilesGroupID = "group_all"
	allGroupMetaKey    = "all_group_meta"
)

// GroupMeta holds the Nyxholm-only display & orchestration settings for the All-Profiles Hermes Group.
// Editing this never modifies any real Hermes Agent server configuration.
type GroupMeta struct {
	ID                    string   `json:"id"`
	Name                  string   `json:"name"`
	Description           string   `json:"description"`
	Color                 string   `json:"color"`
	OrchestratorProfileID string   `json:"orchestratorProfileId"`
	AutoDiscuss           bool     `json:"autoDiscuss"`
	MaxDiscussionTurns    int      `json:"maxDiscussionTurns"`
	MemberIDs             []string `json:"memberIds"`
	UpdatedAt             int64    `json:"updatedAt"`
}

// GroupUpdate describes partial updates to the All-Profiles Group settings.
type GroupUpdate struct {
	Name                  *string `json:"name,omitempty"`
	Description           *string `json:"description,omitempty"`
	Color                 *string `json:"color,omitempty"`
	OrchestratorProfileID *string `json:"orchestratorProfileId,omitempty"`
	AutoDiscuss           *bool   `json:"autoDiscuss,omitempty"`
	MaxDiscussionTurns    *int    `json:"maxDiscussionTurns,omitempty"`
}

const (
	defaultGroupMaxTurns = 6
	minGroupMaxTurns     = 1
	maxGroupMaxTurns     = 12
)

func (s *Service) ensureScopeExists(ctx context.Context, scopeID string) error {
	if scopeID == AllProfilesGroupID {
		return nil
	}
	_, err := s.Get(ctx, scopeID)
	return err
}

// UpdateProfileDisplay updates ONLY a profile's local display metadata in Nyxholm (name, description, color).
// It never touches the Hermes server URL, slug, API key, or remote Hermes configuration.
func (s *Service) UpdateProfileDisplay(ctx context.Context, id, name, description, color string) (Profile, error) {
	name = strings.TrimSpace(name)
	description = strings.TrimSpace(description)
	color = strings.TrimSpace(strings.ToLower(color))
	if name == "" || len(name) > 80 || len(description) > 240 {
		return Profile{}, ErrBadConfig
	}
	if color != "" && !colorOK[color] {
		return Profile{}, ErrBadConfig
	}
	if color == "" {
		cur, err := s.Get(ctx, id)
		if err != nil {
			return Profile{}, err
		}
		color = cur.Color
	}
	res, err := s.DB.ExecContext(ctx, `UPDATE hermes_profiles SET name=?, description=?, color=? WHERE id=?`,
		name, description, color, id)
	if err != nil {
		return Profile{}, err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return Profile{}, ErrNotFound
	}
	return s.Get(ctx, id)
}

type storedGroupMeta struct {
	Name                  string `json:"name"`
	Description           string `json:"description"`
	Color                 string `json:"color"`
	OrchestratorProfileID string `json:"orchestratorProfileId"`
	AutoDiscuss           *bool  `json:"autoDiscuss,omitempty"`
	MaxDiscussionTurns    int    `json:"maxDiscussionTurns,omitempty"`
}

// GetAllGroup returns the All-Profiles Group metadata along with all currently configured Hermes profile IDs.
// If no orchestrator is explicitly selected (or the selected one was deleted), it automatically resolves
// to the user's default Hermes profile (or the first available profile).
func (s *Service) GetAllGroup(ctx context.Context) (GroupMeta, error) {
	meta := GroupMeta{
		ID:                 AllProfilesGroupID,
		Name:               "Grup Hermes",
		Description:        "",
		Color:              "violet",
		AutoDiscuss:        true,
		MaxDiscussionTurns: defaultGroupMaxTurns,
		MemberIDs:          []string{},
	}
	var raw string
	var updatedAt int64
	err := s.DB.QueryRowContext(ctx, `SELECT value, updated_at FROM hermes_settings WHERE key=?`, allGroupMetaKey).Scan(&raw, &updatedAt)
	if err == nil && raw != "" {
		var stored storedGroupMeta
		if json.Unmarshal([]byte(raw), &stored) == nil {
			if strings.TrimSpace(stored.Name) != "" {
				meta.Name = strings.TrimSpace(stored.Name)
			}
			meta.Description = strings.TrimSpace(stored.Description)
			if colorOK[stored.Color] {
				meta.Color = stored.Color
			}
			meta.OrchestratorProfileID = strings.TrimSpace(stored.OrchestratorProfileID)
			if stored.AutoDiscuss != nil {
				meta.AutoDiscuss = *stored.AutoDiscuss
			}
			if stored.MaxDiscussionTurns >= minGroupMaxTurns && stored.MaxDiscussionTurns <= maxGroupMaxTurns {
				meta.MaxDiscussionTurns = stored.MaxDiscussionTurns
			}
		}
		meta.UpdatedAt = updatedAt
	} else if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return GroupMeta{}, err
	}

	profiles, err := s.List(ctx)
	if err != nil {
		return GroupMeta{}, err
	}
	memberIDs := make([]string, 0, len(profiles))
	orchExists := false
	defaultID := ""
	for _, p := range profiles {
		memberIDs = append(memberIDs, p.ID)
		if p.ID == meta.OrchestratorProfileID {
			orchExists = true
		}
		if p.IsDefault && defaultID == "" {
			defaultID = p.ID
		}
	}
	meta.MemberIDs = memberIDs
	if !orchExists {
		if defaultID != "" {
			meta.OrchestratorProfileID = defaultID
		} else if len(profiles) > 0 {
			meta.OrchestratorProfileID = profiles[0].ID
		} else {
			meta.OrchestratorProfileID = ""
		}
	}
	return meta, nil
}

// UpdateAllGroup updates the Nyxholm-only custom display & orchestration settings of the All-Profiles Group.
func (s *Service) UpdateAllGroup(ctx context.Context, upd GroupUpdate) (GroupMeta, error) {
	cur, err := s.GetAllGroup(ctx)
	if err != nil {
		return GroupMeta{}, err
	}
	name := cur.Name
	if upd.Name != nil {
		name = strings.TrimSpace(*upd.Name)
		if name == "" || len(name) > 80 {
			return GroupMeta{}, ErrBadConfig
		}
	}
	desc := cur.Description
	if upd.Description != nil {
		desc = strings.TrimSpace(*upd.Description)
		if len(desc) > 240 {
			return GroupMeta{}, ErrBadConfig
		}
	}
	color := cur.Color
	if upd.Color != nil {
		c := strings.TrimSpace(strings.ToLower(*upd.Color))
		if c == "" {
			c = "violet"
		}
		if !colorOK[c] {
			return GroupMeta{}, ErrBadConfig
		}
		color = c
	}
	orchID := cur.OrchestratorProfileID
	if upd.OrchestratorProfileID != nil {
		cand := strings.TrimSpace(*upd.OrchestratorProfileID)
		if cand != "" {
			if _, err := s.Get(ctx, cand); err != nil {
				return GroupMeta{}, err
			}
		}
		orchID = cand
	}
	autoDiscuss := cur.AutoDiscuss
	if upd.AutoDiscuss != nil {
		autoDiscuss = *upd.AutoDiscuss
	}
	maxTurns := cur.MaxDiscussionTurns
	if upd.MaxDiscussionTurns != nil {
		if *upd.MaxDiscussionTurns < minGroupMaxTurns || *upd.MaxDiscussionTurns > maxGroupMaxTurns {
			return GroupMeta{}, ErrBadConfig
		}
		maxTurns = *upd.MaxDiscussionTurns
	}

	payload, err := json.Marshal(storedGroupMeta{
		Name:                  name,
		Description:           desc,
		Color:                 color,
		OrchestratorProfileID: orchID,
		AutoDiscuss:           &autoDiscuss,
		MaxDiscussionTurns:    maxTurns,
	})
	if err != nil {
		return GroupMeta{}, err
	}
	now := s.Now().UnixMilli()
	if _, err := s.DB.ExecContext(ctx, `INSERT INTO hermes_settings(key,value,updated_at) VALUES(?,?,?)
		ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at`,
		allGroupMetaKey, string(payload), now); err != nil {
		return GroupMeta{}, err
	}
	return s.GetAllGroup(ctx)
}

// doJSON sends a bounded JSON request to Hermes.
func (s *Service) doJSON(ctx context.Context, baseURL, slug, key string, allowPrivate bool, method, apiPath, rawQuery string, body []byte) (int, []byte, string, error) {
	slug, err := profileSlug(baseURL, slug)
	if err != nil {
		return 0, nil, "", err
	}
	target := EndpointURL(baseURL, slug, apiPath, rawQuery)
	var bodyReader io.Reader
	if len(body) > 0 {
		bodyReader = bytes.NewReader(body)
	}
	req, err := http.NewRequestWithContext(ctx, method, target, bodyReader)
	if err != nil {
		return 0, nil, "", ErrBadConfig
	}
	if key != "" {
		req.Header.Set("Authorization", "Bearer "+key)
	}
	req.Header.Set("Accept", "application/json")
	if len(body) > 0 {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := doHermesRequest(s.client(allowPrivate), req, false)
	if err != nil {
		return 0, nil, "", ErrUpstream
	}
	defer func() { _ = resp.Body.Close() }()
	out, err := io.ReadAll(io.LimitReader(resp.Body, maxProxyRead+1))
	if err != nil || len(out) > maxProxyRead {
		return 0, nil, "", ErrUpstream
	}
	return resp.StatusCode, redactJSON(out, key), resp.Header.Get("Content-Type"), nil
}

// Test probes a saved Hermes profile.
func (s *Service) Test(ctx context.Context, id string) (TestResult, error) {
	rec, err := s.loadOne(ctx, id)
	if err != nil {
		return TestResult{}, err
	}
	expected := rec.DefaultModel
	if rec.DefaultProvider != "" {
		expected = ""
	}
	return s.probe(ctx, rec.BaseURL, rec.Slug, rec.key, expected, rec.AllowPrivate), nil
}

// TestRaw probes unsaved connection settings before creating a profile.
func (s *Service) TestRaw(ctx context.Context, baseURL, slug, apiKey string, allowPrivate bool) (TestResult, error) {
	norm, err := NormalizeBaseURL(baseURL, allowPrivate)
	if err != nil {
		return TestResult{}, err
	}
	slug = strings.TrimSpace(slug)
	if _, err := profileSlug(norm, slug); err != nil {
		return TestResult{}, err
	}
	apiKey = strings.TrimSpace(apiKey)
	if len(apiKey) < 2 || len(apiKey) > 512 {
		return TestResult{}, ErrBadConfig
	}
	return s.probe(ctx, norm, slug, apiKey, "", allowPrivate), nil
}

func (s *Service) probe(ctx context.Context, baseURL, slug, apiKey, expected string, allowPrivate bool) TestResult {
	pctx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	start := s.Now()
	res := TestResult{}
	code, body, _, err := s.doJSON(pctx, baseURL, slug, apiKey, allowPrivate, http.MethodGet, "/v1/models", "", nil)
	res.LatencyMs = int(s.Now().Sub(start).Milliseconds())
	if err != nil {
		res.Error = "Hermes Agent unreachable; check the API URL, TLS, and reverse proxy"
		return res
	}
	if code != http.StatusOK {
		res.Error = upstreamHTTPError(code, body, apiKey).Body
		return res
	}
	var models struct {
		Data []struct {
			ID string `json:"id"`
		} `json:"data"`
	}
	if json.Unmarshal(body, &models) != nil {
		res.Error = "Hermes /v1/models did not return JSON; check that this is the API host"
		return res
	}
	for _, model := range models.Data {
		if model.ID = strings.TrimSpace(model.ID); model.ID != "" {
			res.Models = append(res.Models, model.ID)
		}
	}
	if len(res.Models) == 0 {
		res.Error = "Hermes /v1/models did not advertise a model for this profile"
		return res
	}
	res.Model = res.Models[0]
	preferred := expected
	if preferred == "" {
		slug, _ = profileSlug(baseURL, slug)
		preferred = defaultProfileModel(slug)
	}
	for _, model := range res.Models {
		if model == preferred {
			res.Model = model
			break
		}
	}
	if expected != "" && res.Model != expected {
		res.Error = "The configured API model is not listed by Hermes /v1/models"
		return res
	}
	res.OK = true

	// Capabilities and health enrich the result only after authenticated model discovery succeeds.
	metadataCtx, stop := context.WithTimeout(pctx, 2*time.Second)
	defer stop()
	getObject := func(path, key string) map[string]any {
		code, body, _, err := s.doJSON(metadataCtx, baseURL, slug, key, allowPrivate, http.MethodGet, path, "", nil)
		if err != nil || code != http.StatusOK {
			return nil
		}
		var object map[string]any
		if json.Unmarshal(redactJSON(body, apiKey), &object) != nil {
			return nil
		}
		return object
	}
	res.Health = getObject("/health", "")
	if details := getObject("/health/detailed", apiKey); details != nil {
		if res.Health == nil {
			res.Health = details
		} else {
			for name, value := range details {
				res.Health[name] = value
			}
		}
	}
	res.Capabilities = getObject("/v1/capabilities", apiKey)
	return res
}

// Models fetches Hermes's authenticated provider/model inventory via GET /api/model/options
// (falling back to GET /v1/models when running against an older Hermes API server).
func (s *Service) Models(ctx context.Context, id string, refresh bool) (int, []byte, error) {
	rec, err := s.loadOne(ctx, id)
	if err != nil {
		return 0, nil, err
	}
	mctx, cancel := context.WithTimeout(ctx, 25*time.Second)
	defer cancel()
	q := ""
	if refresh {
		q = "refresh=1"
	}
	code, body, _, err := s.doJSON(mctx, rec.BaseURL, rec.Slug, rec.key, rec.AllowPrivate, http.MethodGet, "/api/model/options", q, nil)
	if err != nil {
		return 0, nil, err
	}
	if code == http.StatusUnauthorized || code == http.StatusForbidden {
		return 0, nil, ErrRejected
	}
	if code >= 300 && code < 400 {
		return 0, nil, upstreamHTTPError(code, body, rec.key)
	}
	if code == http.StatusOK && json.Valid(body) {
		// The rich inventory can be a curated subset; add whatever /v1/models advertises as well.
		// A failure here is not fatal: the rich inventory alone is still returned.
		if c2, b2, _, e2 := s.doJSON(mctx, rec.BaseURL, rec.Slug, rec.key, rec.AllowPrivate, http.MethodGet, "/v1/models", "", nil); e2 == nil && c2 == http.StatusOK {
			body = mergeV1Models(body, b2)
		}
		return code, body, nil
	}
	// Fallback to /v1/models
	code2, body2, _, err := s.doJSON(mctx, rec.BaseURL, rec.Slug, rec.key, rec.AllowPrivate, http.MethodGet, "/v1/models", "", nil)
	if err != nil {
		return 0, nil, err
	}
	if code2 == http.StatusUnauthorized || code2 == http.StatusForbidden {
		return 0, nil, ErrRejected
	}
	if code2 != http.StatusOK {
		return 0, nil, upstreamHTTPError(code2, body2, rec.key)
	}
	if !json.Valid(body2) {
		return 0, nil, ErrUpstream
	}
	return code2, body2, nil
}

// Allowlisted proxy paths for Hermes Agent API Server.
var (
	reSessionID       = regexp.MustCompile(`^/api/sessions/[A-Za-z0-9._:-]+$`)
	reSessionMessages = regexp.MustCompile(`^/api/sessions/[A-Za-z0-9._:-]+/messages$`)
	reSessionFork     = regexp.MustCompile(`^/api/sessions/[A-Za-z0-9._:-]+/fork$`)
	reJobID           = regexp.MustCompile(`^/api/jobs/[A-Za-z0-9._:-]+$`)
	reJobAction       = regexp.MustCompile(`^/api/jobs/[A-Za-z0-9._:-]+/(pause|resume|run)$`)
	reRunID           = regexp.MustCompile(`^/v1/runs/[A-Za-z0-9._:-]+$`)
	reRunAction       = regexp.MustCompile(`^/v1/runs/[A-Za-z0-9._:-]+/(stop|approval|clarify|resolve-unknown)$`)
	reMemoryID        = regexp.MustCompile(`^/(?:api|v1)/memory/[A-Za-z0-9._:-]+$`)
)

// RouteAllowed reports whether (method, path) is in the Hermes API Server allowlist.
func RouteAllowed(method, path string) bool {
	if strings.Contains(path, "..") || strings.Contains(path, "\\") || strings.ContainsAny(path, "\r\n\x00") {
		return false
	}
	switch method {
	case http.MethodGet:
		return path == "/health" || path == "/health/detailed" || path == "/v1/capabilities" ||
			path == "/v1/models" || path == "/v1/skills" || path == "/v1/toolsets" ||
			path == "/api/sessions" || reSessionID.MatchString(path) || reSessionMessages.MatchString(path) ||
			path == "/api/jobs" || reJobID.MatchString(path) ||
			path == "/v1/runs" || reRunID.MatchString(path) ||
			path == "/api/memory" || path == "/v1/memory" || reMemoryID.MatchString(path)
	case http.MethodPost:
		return path == "/api/sessions" || reSessionFork.MatchString(path) ||
			path == "/api/jobs" || reJobAction.MatchString(path) ||
			reRunAction.MatchString(path) ||
			path == "/api/memory" || path == "/v1/memory"
	case http.MethodPut:
		return path == "/api/memory" || path == "/v1/memory" || reMemoryID.MatchString(path)
	case http.MethodPatch:
		return reSessionID.MatchString(path) || reJobID.MatchString(path) || reMemoryID.MatchString(path)
	case http.MethodDelete:
		return reSessionID.MatchString(path) || reJobID.MatchString(path) ||
			path == "/api/memory" || path == "/v1/memory" || reMemoryID.MatchString(path)
	}
	return false
}

// HealthSummary probes configured Hermes profiles with a short timeout and returns (total, healthy).
func (s *Service) HealthSummary(ctx context.Context) (total int, healthy int, err error) {
	profiles, err := s.List(ctx)
	if err != nil {
		return 0, 0, err
	}
	total = len(profiles)
	if total == 0 {
		return 0, 0, nil
	}
	pctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	for _, p := range profiles {
		res, terr := s.Test(pctx, p.ID)
		if terr == nil && res.OK {
			healthy++
		}
	}
	return total, healthy, nil
}

// Proxy forwards an allowlisted REST request to the given Hermes profile.
func (s *Service) Proxy(ctx context.Context, id, method, apiPath, rawQuery string, body []byte) (int, []byte, string, error) {
	if !RouteAllowed(method, apiPath) {
		return 0, nil, "", ErrNotAllowed
	}
	rec, err := s.loadOne(ctx, id)
	if err != nil {
		return 0, nil, "", err
	}
	pctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	code, out, ctype, err := s.doJSON(pctx, rec.BaseURL, rec.Slug, rec.key, rec.AllowPrivate, method, apiPath, rawQuery, body)
	if err != nil {
		return 0, nil, "", err
	}
	if code == http.StatusUnauthorized || code == http.StatusForbidden {
		return code, out, ctype, ErrRejected
	}
	if code >= 300 {
		return 0, nil, "", upstreamHTTPError(code, out, rec.key)
	}
	if len(out) != 0 && !json.Valid(out) {
		return 0, nil, "", ErrUpstream
	}
	return code, out, ctype, nil
}

// ChatStreamRequest is the Nyxholm browser request to stream a Hermes Agent chat turn.
type ChatStreamRequest struct {
	SessionID         string            `json:"sessionId,omitempty"`
	SessionKey        string            `json:"sessionKey,omitempty"`
	IdempotencyKey    string            `json:"idempotencyKey,omitempty"`
	Model             string            `json:"model,omitempty"`
	Provider          string            `json:"provider,omitempty"`
	ModelOptions      map[string]any    `json:"modelOptions,omitempty"`
	System            string            `json:"system,omitempty"`
	EnableArtifacts   *bool             `json:"enableArtifacts,omitempty"`
	SkipModuleContext bool              `json:"skipModuleContext,omitempty"`
	Messages          []json.RawMessage `json:"messages"`
	sharedDefaults    *RuntimeDefaults
}

func cleanHeaderVal(s string, maxLen int) string {
	s = strings.TrimSpace(s)
	if len(s) > maxLen || strings.ContainsAny(s, "\r\n\x00") {
		return ""
	}
	return s
}

// ChatCompletion is the non-streaming response exposed by the Nyxholm gateway.
type ChatCompletion struct {
	ID        string          `json:"id"`
	Model     string          `json:"model"`
	Message   json.RawMessage `json:"message"`
	Usage     json.RawMessage `json:"usage"`
	SessionID string          `json:"sessionId,omitempty"`
}

// CompleteChat returns one OpenAI-compatible completion with bounded response size.
func (s *Service) CompleteChat(ctx context.Context, id string, in ChatStreamRequest) (ChatCompletion, error) {
	ctx, cancel := context.WithTimeout(ctx, 5*time.Minute)
	defer cancel()
	upstream, err := s.openChat(ctx, id, in, false)
	if err != nil {
		return ChatCompletion{}, err
	}
	resp := upstream.response
	defer func() { _ = resp.Body.Close() }()
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxProxyRead+1))
	if err != nil || len(body) > maxProxyRead {
		return ChatCompletion{}, ErrUpstream
	}
	var result struct {
		ID      string `json:"id"`
		Model   string `json:"model"`
		Choices []struct {
			Message json.RawMessage `json:"message"`
		} `json:"choices"`
		Usage json.RawMessage `json:"usage"`
	}
	if json.Unmarshal(redactJSON(body, upstream.apiKey), &result) != nil || len(result.Choices) == 0 {
		return ChatCompletion{}, ErrUpstream
	}
	var message struct{ Role string }
	if json.Unmarshal(result.Choices[0].Message, &message) != nil || message.Role != "assistant" {
		return ChatCompletion{}, ErrUpstream
	}
	if result.Model == "" {
		result.Model = upstream.model
	}
	return ChatCompletion{
		ID: result.ID, Model: result.Model, Message: result.Choices[0].Message,
		Usage: result.Usage, SessionID: chatResponseSession(resp, in.SessionID, upstream.apiKey),
	}, nil
}

func chatResponseSession(resp *http.Response, fallback, key string) string {
	if sid := cleanHeaderVal(resp.Header.Get("X-Hermes-Session-Id"), 200); sid != "" && !strings.Contains(sid, key) {
		return sid
	}
	return cleanHeaderVal(fallback, 200)
}

func defaultProfileModel(slug string) string {
	if slug == "" || slug == "default" {
		return "hermes-agent"
	}
	return slug
}

type chatUpstream struct {
	response *http.Response
	model    string
	provider string
	apiKey   string
}

func (s *Service) openChat(ctx context.Context, id string, in ChatStreamRequest, stream bool) (*chatUpstream, error) {
	rec, err := s.loadOne(ctx, id)
	if err != nil {
		return nil, err
	}
	slug, err := profileSlug(rec.BaseURL, rec.Slug)
	if err != nil || !validChatMessages(in.Messages) {
		return nil, ErrBadConfig
	}

	defaults := in.sharedDefaults
	if defaults == nil {
		current, err := s.GetRuntimeDefaults(ctx)
		if err != nil {
			return nil, err
		}
		defaults = &current
	}
	model, provider, opts := defaults.resolve(rec.Profile, slug, in)

	msgs := make([]json.RawMessage, 0, len(in.Messages)+1)
	var sysParts []string
	if s := strings.TrimSpace(in.System); s != "" {
		sysParts = append(sysParts, s)
	} else if s := strings.TrimSpace(rec.SystemPrompt); s != "" {
		sysParts = append(sysParts, s)
	}
	var modEnvelope string
	if !in.SkipModuleContext {
		sysParts = append(sysParts, MarkdownSystemInstructions)
		if in.EnableArtifacts == nil || *in.EnableArtifacts {
			sysParts = append(sysParts, ArtifactSystemInstructions)
		}
		var modSys string
		modSys, modEnvelope = s.buildModuleContext(ctx, rec.Profile)
		if modSys != "" {
			sysParts = append(sysParts, modSys)
		}
	}
	sys := strings.Join(sysParts, "\n\n")
	if sys != "" {
		sb, _ := json.Marshal(map[string]string{"role": "system", "content": sys})
		msgs = append(msgs, sb)
	}
	msgs = append(msgs, injectUserModuleContext(in.Messages, modEnvelope)...)

	payload := map[string]any{
		"model":    model,
		"messages": msgs,
		"stream":   stream,
	}
	if provider != "" {
		payload["provider"] = provider
	}
	if len(opts) > 0 {
		payload["model_options"] = opts
	}

	rawBody, err := json.Marshal(payload)
	if err != nil || len(rawBody) > maxBodyBytes {
		return nil, ErrBadConfig
	}

	target := EndpointURL(rec.BaseURL, slug, "/v1/chat/completions", "")
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, target, bytes.NewReader(rawBody))
	if err != nil {
		return nil, ErrBadConfig
	}
	req.Header.Set("Authorization", "Bearer "+rec.key)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")
	if stream {
		req.Header.Set("Accept", "text/event-stream")
	}
	if sid := cleanHeaderVal(in.SessionID, 200); sid != "" {
		req.Header.Set("X-Hermes-Session-Id", sid)
	}
	if skey := cleanHeaderVal(in.SessionKey, 256); skey != "" {
		req.Header.Set("X-Hermes-Session-Key", skey)
	}
	ikey := cleanHeaderVal(in.IdempotencyKey, 255)
	if ikey == "" {
		ikey = uuid.NewString()
	}
	req.Header.Set("Idempotency-Key", ikey)

	resp, err := doHermesRequest(s.client(rec.AllowPrivate), req, true)
	if err != nil {
		return nil, ErrUpstream
	}
	if resp.StatusCode != http.StatusOK {
		defer func() { _ = resp.Body.Close() }()
		errBody, _ := io.ReadAll(io.LimitReader(resp.Body, 16<<10))
		return nil, upstreamHTTPError(resp.StatusCode, errBody, rec.key)
	}
	return &chatUpstream{response: resp, model: model, provider: provider, apiKey: rec.key}, nil
}

// StreamChat proxies a streaming chat turn to Hermes POST /v1/chat/completions (SSE)
// and emits normalized SSE events to w:
//   - meta: {sessionId, sessionKey, profileId, model, provider}
//   - delta: {text}
//   - reasoning: {text}
//   - runtime: {model, provider, route_source} when reported by Hermes
//   - tool: {tool, emoji, label, toolCallId, status, detail}
//   - approval: {raw Hermes approval.request payload}
//   - clarify: {raw Hermes clarify.request payload}
//   - done: {finishReason, usage, runtime, errorCode, sessionId}
//   - error: {message, code, status}
func (s *Service) StreamChat(ctx context.Context, id string, in ChatStreamRequest, w http.ResponseWriter) error {
	rc := http.NewResponseController(w)
	return s.consumeChat(ctx, id, in, func(sid string) {
		_ = rc.SetWriteDeadline(time.Now().Add(15 * time.Minute))
		w.Header().Set("Content-Type", "text/event-stream")
		w.Header().Set("Cache-Control", "no-store, no-transform")
		w.Header().Set("X-Accel-Buffering", "no")
		if sid != "" {
			w.Header().Set("X-Hermes-Session-Id", sid)
		}
		w.WriteHeader(http.StatusOK)
	}, func(event string, v map[string]any) {
		b, _ := json.Marshal(v)
		_, _ = fmt.Fprintf(w, "event: %s\ndata: %s\n\n", event, b)
		_ = rc.Flush()
	}, func() {
		_, _ = fmt.Fprint(w, ": keepalive\n\n")
		_ = rc.Flush()
	})
}

// StreamTextDeltas streams assistant text deltas from a Hermes profile to onDelta.
func (s *Service) StreamTextDeltas(ctx context.Context, id string, in ChatStreamRequest, onDelta func(string)) error {
	var streamErr error
	err := s.consumeChat(ctx, id, in, nil, func(event string, v map[string]any) {
		switch event {
		case "delta":
			if text, ok := v["text"].(string); ok && text != "" && onDelta != nil {
				onDelta(text)
			}
		case "error":
			if msg, ok := v["message"].(string); ok && msg != "" && streamErr == nil {
				streamErr = errors.New(msg)
			}
		}
	}, nil)
	if err != nil {
		return err
	}
	return streamErr
}

func (s *Service) consumeChat(ctx context.Context, id string, in ChatStreamRequest, begin func(string), emit func(string, map[string]any), keepalive func()) error {
	ctx, cancel := context.WithTimeout(ctx, 15*time.Minute)
	defer cancel()
	upstream, err := s.openChat(ctx, id, in, true)
	if err != nil {
		return err
	}
	resp := upstream.response
	defer func() { _ = resp.Body.Close() }()
	if contentType, _, _ := mime.ParseMediaType(resp.Header.Get("Content-Type")); contentType != "text/event-stream" {
		return &UpstreamError{Status: http.StatusBadGateway, Body: "Hermes did not return an SSE stream; check reverse proxy routing"}
	}
	echoSID := chatResponseSession(resp, in.SessionID, upstream.apiKey)
	if begin != nil {
		begin(echoSID)
	}

	emit("meta", map[string]any{
		"profileId":  id,
		"sessionId":  echoSID,
		"sessionKey": cleanHeaderVal(in.SessionKey, 256),
		"model":      upstream.model,
		"provider":   upstream.provider,
	})

	scanner := bufio.NewScanner(resp.Body)
	scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)

	var (
		curEvent     string
		dataLines    []string
		finishReason string
		lastUsage    map[string]any
		lastRuntime  map[string]any
		lastErrCode  string
		lastRunID    string
		sentDone     bool
	)

	flushFrame := func() {
		if len(dataLines) == 0 {
			curEvent = ""
			return
		}
		raw := strings.Join(dataLines, "\n")
		evName := curEvent
		curEvent = ""
		dataLines = dataLines[:0]

		trimmed := strings.TrimSpace(raw)
		if trimmed == "" {
			return
		}
		if trimmed == "[DONE]" {
			if !sentDone {
				sentDone = true
				emit("done", map[string]any{
					"finishReason": finishReason,
					"usage":        lastUsage,
					"runtime":      lastRuntime,
					"errorCode":    lastErrCode,
					"sessionId":    echoSID,
					"runId":        lastRunID,
				})
			}
			return
		}

		var obj map[string]any
		if json.Unmarshal(redactJSON([]byte(trimmed), upstream.apiKey), &obj) != nil {
			return
		}

		if rid, ok := obj["id"].(string); ok && rid != "" && lastRunID == "" {
			lastRunID = rid
		}
		if rid, ok := obj["run_id"].(string); ok && rid != "" && rid != lastRunID {
			lastRunID = rid
			if begin == nil {
				emit("run", map[string]any{"runId": rid})
			}
		}

		switch evName {
		case "hermes.tool.progress", "tool.started", "tool.completed", "tool.failed":
			if evName == "tool.started" {
				obj["status"] = "running"
			} else if evName == "tool.completed" {
				if _, ok := obj["status"]; !ok {
					obj["status"] = "completed"
				}
			} else if evName == "tool.failed" {
				obj["status"] = "error"
			}
			emit("tool", obj)
			return
		case "approval.request":
			emit("approval", obj)
			return
		case "clarify.request":
			emit("clarify", obj)
			return
		case "hermes.status":
			emit("status", obj)
			return
		}

		if u, ok := obj["usage"].(map[string]any); ok && len(u) > 0 {
			lastUsage = u
		}
		if rt, ok := obj["runtime"].(map[string]any); ok && len(rt) > 0 {
			lastRuntime = rt
			emit("runtime", rt)
		}
		if hm, ok := obj["hermes"].(map[string]any); ok {
			if ec, ok := hm["error_code"].(string); ok && ec != "" {
				lastErrCode = ec
			}
		}
		if errField, ok := obj["error"].(map[string]any); ok {
			msg, _ := errField["message"].(string)
			code, _ := errField["code"].(string)
			if msg == "" {
				msg = "Hermes returned an error"
			}
			emit("error", map[string]any{"message": msg, "code": code})
			return
		}

		choices, _ := obj["choices"].([]any)
		for _, c := range choices {
			cm, _ := c.(map[string]any)
			if cm == nil {
				continue
			}
			if fr, ok := cm["finish_reason"].(string); ok && fr != "" {
				finishReason = fr
			}
			delta, _ := cm["delta"].(map[string]any)
			if delta != nil {
				if rcText, ok := delta["reasoning_content"].(string); ok && rcText != "" {
					emit("reasoning", map[string]any{"text": rcText})
				}
				if content, ok := delta["content"].(string); ok && content != "" {
					emit("delta", map[string]any{"text": content})
				}
			}
			// Handle non-streaming-shaped fallback chunks if any
			if msgObj, ok := cm["message"].(map[string]any); ok {
				if rcText, ok := msgObj["reasoning_content"].(string); ok && rcText != "" {
					emit("reasoning", map[string]any{"text": rcText})
				}
				if content, ok := msgObj["content"].(string); ok && content != "" {
					emit("delta", map[string]any{"text": content})
				}
			}
		}
	}

	for scanner.Scan() {
		line := strings.TrimSuffix(scanner.Text(), "\r")
		if line == "" {
			flushFrame()
			if sentDone {
				break
			}
			continue
		}
		if strings.HasPrefix(line, ":") {
			// Forward SSE keepalive comments so proxies and browser stay alive during long tool runs.
			if keepalive != nil {
				keepalive()
			}
			continue
		}
		if strings.HasPrefix(line, "event:") {
			curEvent = strings.TrimSpace(line[6:])
			continue
		}
		if strings.HasPrefix(line, "data:") {
			dataLines = append(dataLines, strings.TrimPrefix(line[5:], " "))
		}
	}
	flushFrame()

	if ctx.Err() != nil {
		if begin == nil && !sentDone {
			emit("error", map[string]any{"message": "Hermes stream interrupted"})
		}
		return nil
	}
	if !sentDone && (scanner.Err() != nil || finishReason == "") {
		emit("error", map[string]any{"message": "Stream interrupted"})
		return nil
	}
	if !sentDone {
		emit("done", map[string]any{
			"finishReason": finishReason,
			"usage":        lastUsage,
			"runtime":      lastRuntime,
			"errorCode":    lastErrCode,
			"sessionId":    echoSID,
			"runId":        lastRunID,
		})
	}
	return nil
}

// UpstreamError represents an HTTP error returned by Hermes Agent before streaming began.
type UpstreamError struct {
	Status int
	Body   string
}

func (e *UpstreamError) Error() string {
	return fmt.Sprintf("hermesx: upstream HTTP %d: %s", e.Status, e.Body)
}

func extractHermesError(body []byte, status int) string {
	var parsed map[string]any
	if json.Unmarshal(body, &parsed) == nil {
		if eObj, ok := parsed["error"].(map[string]any); ok {
			if msg, ok := eObj["message"].(string); ok && msg != "" {
				return msg
			}
		}
		if msg, ok := parsed["error"].(string); ok && msg != "" {
			return msg
		}
		if msg, ok := parsed["detail"].(string); ok && msg != "" {
			return msg
		}
		if msg, ok := parsed["message"].(string); ok && msg != "" {
			return msg
		}
	}
	return http.StatusText(status)
}
