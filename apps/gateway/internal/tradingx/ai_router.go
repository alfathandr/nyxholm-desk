package tradingx

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"time"
)

// Router model IDs (Antigravity model catalog).
const (
	ModelClaudeSonnet55Thinking = "claude-sonnet-5-5-thinking"
	ModelGemini4Neon            = "gemini-4-neon"
	ModelGemini4Carbon          = "gemini-4-carbon"
	ModelGemini4Hydrogen        = "gemini-4-hydrogen"
	ModelGemini4Argon           = "gemini-4-argon"
	ModelCustom                 = "custom"
)

// Reasoning effort levels understood by the router.
const (
	EffortDefault  = "default"
	EffortThinking = "thinking"
	EffortLow      = "low"
	EffortMedium   = "medium"
	EffortHigh     = "high"
	EffortXHigh    = "xhigh"
)

// Quota families (each family has its own 5-hour quota window on Antigravity).
const (
	QuotaFamilyPartnerClaude = "partner_claude"
	QuotaFamilyGemini        = "gemini"
	QuotaFamilyCustom        = "custom"
)

// Task roles served by the router.
const (
	RoleFastScannerAndGuard     = "fast_scanner_and_guard"
	RoleSessionGameplanAndFlip  = "session_gameplan_and_flip"
	RoleDeepAuditAndReeval      = "deep_audit_and_reeval"
	RoleDailyResearchJournal    = "daily_research_journal"
	RoleBacktradeReplayAgent    = "backtrade_replay_agent"
	RoleWhatsAppMessageComposer = "whatsapp_message_composer"
)

// Router presets.
const (
	PresetOptimalAntigravity   = "optimal_antigravity"
	PresetSingleNeonAutoEffort = "single_neon_auto_effort"
	PresetFullHydrogen         = "full_hydrogen"
	PresetClaudeOnly           = "claude_only"
	PresetCustom               = "custom"
	PresetLegacySingle         = "legacy_single"
)

// Router transports (per-role override of AIConfig.Mode).
const (
	RouterTransportInherit = ""
	RouterTransportHermes  = AIModeHermes
	RouterTransportCLI     = AIModeCLI
)

const (
	routerMaxTimeoutSeconds    = 600
	routerLegacyTimeoutSeconds = 90
)

// ErrInvalidRouterConfig indicates an invalid router configuration or preset.
var ErrInvalidRouterConfig = errors.New("tradingx: invalid ai router config")

// AIRouterModel is one entry of the router model catalog.
type AIRouterModel struct {
	ID            string   `json:"id"`
	Label         string   `json:"label"`
	ShortLabel    string   `json:"shortLabel"`
	Efforts       []string `json:"efforts"`
	DefaultEffort string   `json:"defaultEffort"`
	QuotaFamily   string   `json:"quotaFamily"`
	Deprecated    bool     `json:"deprecated"`
	Badge         string   `json:"badge,omitempty"`
	MigrateTo     string   `json:"migrateTo,omitempty"`
	FreeText      bool     `json:"freeText"`
}

// AIRouterRole describes one task role.
type AIRouterRole struct {
	ID          string `json:"id"`
	Index       int    `json:"index"`
	Label       string `json:"label"`
	Description string `json:"description"`
}

// AIRoleRoute is the per-role model chain (primary -> fallback1 -> fallback2).
type AIRoleRoute struct {
	PrimaryModel    string `json:"primaryModel"`
	PrimaryEffort   string `json:"primaryEffort"`
	Fallback1Model  string `json:"fallback1Model"`
	Fallback1Effort string `json:"fallback1Effort"`
	Fallback2Model  string `json:"fallback2Model"`
	Fallback2Effort string `json:"fallback2Effort"`
	TimeoutSeconds  int    `json:"timeoutSeconds"`
	Transport       string `json:"transport,omitempty"`     // "" (inherit AIConfig.Mode) | "hermes" | "cli"
	CustomModelID   string `json:"customModelId,omitempty"` // free-text model ID for "custom" slots ("" = legacy single model)

	// Optional per-slot Hermes routing. Provider is sent to Hermes with the model, so a model such
	// as Claude can be served by Anthropic while another slot stays on Antigravity. ProfileID picks
	// the Hermes profile that serves the slot ("" = the Trading Hermes profile).
	PrimaryProvider    string `json:"primaryProvider,omitempty"`
	PrimaryProfileID   string `json:"primaryProfileId,omitempty"`
	Fallback1Provider  string `json:"fallback1Provider,omitempty"`
	Fallback1ProfileID string `json:"fallback1ProfileId,omitempty"`
	Fallback2Provider  string `json:"fallback2Provider,omitempty"`
	Fallback2ProfileID string `json:"fallback2ProfileId,omitempty"`
}

// AIRouterPreset is a named, ready-made role configuration.
type AIRouterPreset struct {
	ID    string                 `json:"id"`
	Label string                 `json:"label"`
	Roles map[string]AIRoleRoute `json:"roles"`
}

// AIRouterConfig is the persisted multi-role router configuration.
type AIRouterConfig struct {
	Configured bool                   `json:"configured"` // false = legacy single AIConfig for every role
	Preset     string                 `json:"preset"`
	Roles      map[string]AIRoleRoute `json:"roles"`
	Revision   int64                  `json:"revision"`
	UpdatedAt  int64                  `json:"updatedAt"`
}

var routerCatalog = []AIRouterModel{
	{ID: ModelClaudeSonnet55Thinking, Label: "Claude Sonnet 5.5 (Thinking)", ShortLabel: "Claude Sonnet 5.5", Efforts: []string{EffortThinking, EffortHigh, EffortMedium}, DefaultEffort: EffortThinking, QuotaFamily: QuotaFamilyPartnerClaude},
	{ID: ModelGemini4Neon, Label: "Gemini 4 Neon", ShortLabel: "Gemini 4 Neon", Efforts: []string{EffortLow, EffortMedium, EffortHigh, EffortXHigh}, DefaultEffort: EffortMedium, QuotaFamily: QuotaFamilyGemini},
	{ID: ModelGemini4Carbon, Label: "Gemini 4 Carbon", ShortLabel: "Gemini 4 Carbon", Efforts: []string{EffortLow, EffortMedium, EffortHigh}, DefaultEffort: EffortMedium, QuotaFamily: QuotaFamilyGemini},
	{ID: ModelGemini4Hydrogen, Label: "Gemini 4 Hydrogen", ShortLabel: "Gemini 4 Hydrogen", Efforts: []string{EffortLow, EffortMedium, EffortHigh, EffortXHigh}, DefaultEffort: EffortLow, QuotaFamily: QuotaFamilyGemini},
	{ID: ModelGemini4Argon, Label: "Gemini 4 Argon", ShortLabel: "Gemini 4 Argon", Efforts: []string{EffortLow, EffortMedium, EffortHigh}, DefaultEffort: EffortMedium, QuotaFamily: QuotaFamilyGemini, Deprecated: true, Badge: "Leaving Soon", MigrateTo: ModelGemini4Neon},
	{ID: ModelCustom, Label: "Custom Model / Hermes Profile / CLI", ShortLabel: "Model Kustom", Efforts: []string{EffortDefault, EffortThinking, EffortLow, EffortMedium, EffortHigh}, DefaultEffort: EffortDefault, QuotaFamily: QuotaFamilyCustom, FreeText: true},
}

var routerRoles = []AIRouterRole{
	{ID: RoleFastScannerAndGuard, Index: 1, Label: "Fast Scanner & Guard", Description: "Pemindaian cepat setiap siklus dan penjaga posisi terbuka."},
	{ID: RoleSessionGameplanAndFlip, Index: 2, Label: "Session Gameplan & Flip", Description: "Rencana sesi dan keputusan flip arah."},
	{ID: RoleDeepAuditAndReeval, Index: 3, Label: "Deep Audit", Description: "Audit mendalam dan evaluasi ulang posisi."},
	{ID: RoleDailyResearchJournal, Index: 4, Label: "Daily Research Journal", Description: "Riset harian dan jurnal trading."},
	{ID: RoleBacktradeReplayAgent, Index: 5, Label: "Backtrade Replay", Description: "Replay dan evaluasi transaksi historis."},
	{ID: RoleWhatsAppMessageComposer, Index: 6, Label: "WhatsApp Composer", Description: "Penyusun pesan WhatsApp (formatter deterministik di sisi pemanggil)."},
}

// AIRouterCatalog returns a copy of the router model catalog.
func AIRouterCatalog() []AIRouterModel {
	out := make([]AIRouterModel, len(routerCatalog))
	for i, m := range routerCatalog {
		m.Efforts = slices.Clone(m.Efforts)
		out[i] = m
	}
	return out
}

// AIRouterRoles returns the router task roles in display order.
func AIRouterRoles() []AIRouterRole { return slices.Clone(routerRoles) }

// LookupRouterModel returns the catalog entry for id.
func LookupRouterModel(id string) (AIRouterModel, bool) {
	for _, m := range routerCatalog {
		if m.ID == id {
			return m, true
		}
	}
	return AIRouterModel{}, false
}

// LookupRouterRole returns the role definition for id.
func LookupRouterRole(id string) (AIRouterRole, bool) {
	for _, r := range routerRoles {
		if r.ID == id {
			return r, true
		}
	}
	return AIRouterRole{}, false
}

func route(pm, pe, f1m, f1e, f2m, f2e string, timeout int) AIRoleRoute {
	return AIRoleRoute{PrimaryModel: pm, PrimaryEffort: pe, Fallback1Model: f1m, Fallback1Effort: f1e, Fallback2Model: f2m, Fallback2Effort: f2e, TimeoutSeconds: timeout}
}

// Claude Only preset target: the Anthropic provider on Hermes, independent of Antigravity.
const (
	ClaudeOnlyProvider = "anthropic"
	ClaudeOnlyModel    = "claude-sonnet-5-5"
)

func claudeRoute(effort string, timeout int) AIRoleRoute {
	r := route(CustomSlotPrefix+ClaudeOnlyModel, effort, "", "", "", "", timeout)
	r.PrimaryProvider = ClaudeOnlyProvider
	return r
}

// AIRouterPresets returns the built-in presets.
func AIRouterPresets() []AIRouterPreset {
	const (
		cl = ModelClaudeSonnet55Thinking
		ne = ModelGemini4Neon
		ca = ModelGemini4Carbon
		hy = ModelGemini4Hydrogen
	)
	return []AIRouterPreset{
		{
			ID:    PresetOptimalAntigravity,
			Label: "Optimal Antigravity",
			Roles: map[string]AIRoleRoute{
				RoleFastScannerAndGuard:     route(hy, EffortLow, ne, EffortLow, ca, EffortLow, 45),
				RoleSessionGameplanAndFlip:  route(ne, EffortHigh, cl, EffortThinking, ca, EffortHigh, 90),
				RoleDeepAuditAndReeval:      route(cl, EffortThinking, ne, EffortXHigh, ca, EffortHigh, 180),
				RoleDailyResearchJournal:    route(cl, EffortThinking, ne, EffortXHigh, ca, EffortHigh, 240),
				RoleBacktradeReplayAgent:    route(hy, EffortLow, ne, EffortLow, ca, EffortLow, 45),
				RoleWhatsAppMessageComposer: route(hy, EffortLow, "", "", "", "", 4),
			},
		},
		{
			ID:    PresetSingleNeonAutoEffort,
			Label: "Single Neon (Auto Effort)",
			Roles: map[string]AIRoleRoute{
				RoleFastScannerAndGuard:     route(ne, EffortLow, ca, EffortLow, "", "", 45),
				RoleSessionGameplanAndFlip:  route(ne, EffortHigh, ca, EffortHigh, "", "", 90),
				RoleDeepAuditAndReeval:      route(ne, EffortXHigh, ca, EffortHigh, "", "", 180),
				RoleDailyResearchJournal:    route(ne, EffortXHigh, ca, EffortHigh, "", "", 240),
				RoleBacktradeReplayAgent:    route(ne, EffortLow, ca, EffortLow, "", "", 45),
				RoleWhatsAppMessageComposer: route(ne, EffortLow, ca, EffortLow, "", "", 4),
			},
		},
		{
			ID:    PresetClaudeOnly,
			Label: "Claude Only",
			Roles: map[string]AIRoleRoute{
				RoleFastScannerAndGuard:     claudeRoute(EffortMedium, 45),
				RoleSessionGameplanAndFlip:  claudeRoute(EffortHigh, 90),
				RoleDeepAuditAndReeval:      claudeRoute(EffortThinking, 180),
				RoleDailyResearchJournal:    claudeRoute(EffortThinking, 240),
				RoleBacktradeReplayAgent:    claudeRoute(EffortMedium, 45),
				RoleWhatsAppMessageComposer: claudeRoute(EffortMedium, 8),
			},
		},
		{
			ID:    PresetFullHydrogen,
			Label: "Full Hydrogen",
			Roles: map[string]AIRoleRoute{
				RoleFastScannerAndGuard:     route(hy, EffortLow, ne, EffortLow, "", "", 45),
				RoleSessionGameplanAndFlip:  route(hy, EffortMedium, ne, EffortMedium, "", "", 90),
				RoleDeepAuditAndReeval:      route(hy, EffortXHigh, ne, EffortXHigh, "", "", 180),
				RoleDailyResearchJournal:    route(hy, EffortXHigh, ne, EffortXHigh, "", "", 240),
				RoleBacktradeReplayAgent:    route(hy, EffortLow, ne, EffortLow, "", "", 45),
				RoleWhatsAppMessageComposer: route(hy, EffortLow, ne, EffortLow, "", "", 4),
			},
		},
	}
}

// LookupRouterPreset returns a preset by id.
func LookupRouterPreset(id string) (AIRouterPreset, bool) {
	for _, p := range AIRouterPresets() {
		if p.ID == id {
			return p, true
		}
	}
	return AIRouterPreset{}, false
}

// LegacyRouterConfig maps the single AIConfig onto every role: one "custom" slot with the
// legacy model (empty customModelId), default effort and no fallbacks.
func LegacyRouterConfig() AIRouterConfig {
	roles := make(map[string]AIRoleRoute, len(routerRoles))
	for _, r := range routerRoles {
		roles[r.ID] = AIRoleRoute{PrimaryModel: ModelCustom, PrimaryEffort: EffortDefault, TimeoutSeconds: routerLegacyTimeoutSeconds}
	}
	return AIRouterConfig{Configured: false, Preset: PresetLegacySingle, Roles: roles}
}

// RouterConfigFromPreset builds a configured router config from a preset id.
func RouterConfigFromPreset(id string) (AIRouterConfig, error) {
	p, ok := LookupRouterPreset(strings.TrimSpace(id))
	if !ok {
		return AIRouterConfig{}, fmt.Errorf("%w: unknown preset %q", ErrInvalidRouterConfig, id)
	}
	return ValidateRouterConfig(AIRouterConfig{Configured: true, Preset: p.ID, Roles: p.Roles})
}

// CustomSlotPrefix marks a slot model that carries its own free-text model id, for example a model
// advertised by the Hermes profile ("custom:anthropic/claude-sonnet-4.6"). The id keeps its case.
const CustomSlotPrefix = ModelCustom + ":"

// SplitCustomSlot returns the model id of a "custom:<id>" slot value.
func SplitCustomSlot(model string) (string, bool) {
	id, ok := strings.CutPrefix(strings.TrimSpace(model), CustomSlotPrefix)
	return id, ok && id != ""
}

var claudeSonnet55Re = regexp.MustCompile(`(?i)claude[-.]sonnet[-.]5[-.]5`)

// customEffortsFor lists the efforts a custom slot accepts. Claude Sonnet 5.5 has no "low".
func customEffortsFor(id string) []string {
	if claudeSonnet55Re.MatchString(id) {
		return []string{EffortDefault, EffortThinking, EffortMedium, EffortHigh}
	}
	return []string{EffortDefault, EffortThinking, EffortLow, EffortMedium, EffortHigh}
}

func normalizeSlot(model, effort string) (string, string, error) {
	if id, ok := SplitCustomSlot(model); ok {
		if !safeModelRe.MatchString(id) {
			return "", "", fmt.Errorf("%w: invalid custom model id", ErrInvalidRouterConfig)
		}
		effort = strings.ToLower(strings.TrimSpace(effort))
		if effort == "" {
			effort = EffortDefault
		}
		if allowed := customEffortsFor(id); !slices.Contains(allowed, effort) {
			return "", "", fmt.Errorf("%w: effort %q is not supported by %s (allowed: %s)", ErrInvalidRouterConfig, effort, id, strings.Join(allowed, ", "))
		}
		return CustomSlotPrefix + id, effort, nil
	}
	model = strings.ToLower(strings.TrimSpace(model))
	effort = strings.ToLower(strings.TrimSpace(effort))
	if model == "" {
		if effort != "" {
			return "", "", fmt.Errorf("%w: effort %q set without a model", ErrInvalidRouterConfig, effort)
		}
		return "", "", nil
	}
	m, ok := LookupRouterModel(model)
	if !ok {
		return "", "", fmt.Errorf("%w: unknown model %q", ErrInvalidRouterConfig, model)
	}
	if effort == "" {
		effort = m.DefaultEffort
	}
	if !slices.Contains(m.Efforts, effort) {
		return "", "", fmt.Errorf("%w: effort %q is not supported by %s (allowed: %s)", ErrInvalidRouterConfig, effort, m.Label, strings.Join(m.Efforts, ", "))
	}
	return model, effort, nil
}

var profileIDRe = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`)

// normalizeSlotRouting validates the optional provider and profile of one slot. Both only apply
// to custom slots; a catalog model keeps the legacy Hermes provider.
func normalizeSlotRouting(model, provider, profileID string) (string, string, error) {
	provider, profileID = strings.TrimSpace(provider), strings.TrimSpace(profileID)
	if provider == "" && profileID == "" {
		return "", "", nil
	}
	if _, ok := SplitCustomSlot(model); !ok {
		return "", "", fmt.Errorf("%w: provider and profile only apply to custom models", ErrInvalidRouterConfig)
	}
	if provider != "" && !providerSlugRe.MatchString(provider) {
		return "", "", fmt.Errorf("%w: invalid provider %q", ErrInvalidRouterConfig, truncateRunes(provider, 40))
	}
	if profileID != "" && !profileIDRe.MatchString(profileID) {
		return "", "", fmt.Errorf("%w: invalid profile id", ErrInvalidRouterConfig)
	}
	return provider, profileID, nil
}

// ValidateRoleRoute normalizes and validates one role route.
func ValidateRoleRoute(in AIRoleRoute) (AIRoleRoute, error) {
	var out AIRoleRoute
	var err error
	if out.PrimaryModel, out.PrimaryEffort, err = normalizeSlot(in.PrimaryModel, in.PrimaryEffort); err != nil {
		return AIRoleRoute{}, err
	}
	if out.PrimaryModel == "" {
		return AIRoleRoute{}, fmt.Errorf("%w: primaryModel is required", ErrInvalidRouterConfig)
	}
	if out.Fallback1Model, out.Fallback1Effort, err = normalizeSlot(in.Fallback1Model, in.Fallback1Effort); err != nil {
		return AIRoleRoute{}, err
	}
	if out.Fallback2Model, out.Fallback2Effort, err = normalizeSlot(in.Fallback2Model, in.Fallback2Effort); err != nil {
		return AIRoleRoute{}, err
	}
	if out.PrimaryProvider, out.PrimaryProfileID, err = normalizeSlotRouting(out.PrimaryModel, in.PrimaryProvider, in.PrimaryProfileID); err != nil {
		return AIRoleRoute{}, err
	}
	if out.Fallback1Provider, out.Fallback1ProfileID, err = normalizeSlotRouting(out.Fallback1Model, in.Fallback1Provider, in.Fallback1ProfileID); err != nil {
		return AIRoleRoute{}, err
	}
	if out.Fallback2Provider, out.Fallback2ProfileID, err = normalizeSlotRouting(out.Fallback2Model, in.Fallback2Provider, in.Fallback2ProfileID); err != nil {
		return AIRoleRoute{}, err
	}
	if out.Fallback2Model != "" && out.Fallback1Model == "" {
		return AIRoleRoute{}, fmt.Errorf("%w: fallback2Model requires fallback1Model", ErrInvalidRouterConfig)
	}
	out.TimeoutSeconds = in.TimeoutSeconds
	if out.TimeoutSeconds < 1 || out.TimeoutSeconds > routerMaxTimeoutSeconds {
		return AIRoleRoute{}, fmt.Errorf("%w: timeoutSeconds must be between 1 and %d", ErrInvalidRouterConfig, routerMaxTimeoutSeconds)
	}
	out.Transport = strings.ToLower(strings.TrimSpace(in.Transport))
	switch out.Transport {
	case RouterTransportInherit, RouterTransportHermes, RouterTransportCLI:
	default:
		return AIRoleRoute{}, fmt.Errorf("%w: transport must be '', 'hermes' or 'cli'", ErrInvalidRouterConfig)
	}
	out.CustomModelID = strings.TrimSpace(in.CustomModelID)
	if out.CustomModelID != "" && !safeModelRe.MatchString(out.CustomModelID) {
		return AIRoleRoute{}, fmt.Errorf("%w: invalid customModelId", ErrInvalidRouterConfig)
	}
	return out, nil
}

// retiredRouterRole may still be present in a stored config or sent by an older client. It is dropped,
// not rejected: rejecting it would fall back to the legacy single model and re-route every AI call.
const retiredRouterRole = "position_guardian"

// ValidateRouterConfig validates a full router config; every role must be present.
func ValidateRouterConfig(in AIRouterConfig) (AIRouterConfig, error) {
	out := AIRouterConfig{
		Configured: true,
		Preset:     strings.TrimSpace(in.Preset),
		Roles:      make(map[string]AIRoleRoute, len(routerRoles)),
		Revision:   in.Revision,
		UpdatedAt:  in.UpdatedAt,
	}
	if out.Preset == "" {
		out.Preset = PresetCustom
	}
	if out.Preset != PresetCustom {
		if _, ok := LookupRouterPreset(out.Preset); !ok {
			return AIRouterConfig{}, fmt.Errorf("%w: unknown preset %q", ErrInvalidRouterConfig, out.Preset)
		}
	}
	for id := range in.Roles {
		if _, ok := LookupRouterRole(id); !ok && id != retiredRouterRole {
			return AIRouterConfig{}, fmt.Errorf("%w: unknown role %q", ErrInvalidRouterConfig, id)
		}
	}
	for _, r := range routerRoles {
		rr, ok := in.Roles[r.ID]
		if !ok {
			return AIRouterConfig{}, fmt.Errorf("%w: role %q is missing", ErrInvalidRouterConfig, r.ID)
		}
		v, err := ValidateRoleRoute(rr)
		if err != nil {
			return AIRouterConfig{}, fmt.Errorf("%s: %w", r.ID, err)
		}
		out.Roles[r.ID] = v
	}
	return out, nil
}

// LoadRouterConfig reads the router config; with no stored row it returns LegacyRouterConfig.
func LoadRouterConfig(ctx context.Context, db *sql.DB) (AIRouterConfig, error) {
	if db == nil {
		return LegacyRouterConfig(), nil
	}
	var raw string
	var rev, updated int64
	err := db.QueryRowContext(ctx, `SELECT config_json, revision, updated_at FROM trading_ai_router WHERE id = 1`).Scan(&raw, &rev, &updated)
	if errors.Is(err, sql.ErrNoRows) {
		return LegacyRouterConfig(), nil
	}
	if err != nil {
		return LegacyRouterConfig(), err
	}
	var stored AIRouterConfig
	if err := json.Unmarshal([]byte(raw), &stored); err != nil {
		return LegacyRouterConfig(), fmt.Errorf("tradingx: decode router config: %w", err)
	}
	cfg, err := ValidateRouterConfig(stored)
	if err != nil {
		return LegacyRouterConfig(), err
	}
	cfg.Revision, cfg.UpdatedAt = rev, updated
	return cfg, nil
}

// SaveRouterConfig validates and persists cfg, bumping the revision.
func SaveRouterConfig(ctx context.Context, db *sql.DB, in AIRouterConfig) (AIRouterConfig, error) {
	cfg, err := ValidateRouterConfig(in)
	if err != nil {
		return AIRouterConfig{}, err
	}
	cfg.UpdatedAt = time.Now().Unix()
	if db == nil {
		cfg.Revision = in.Revision + 1
		return cfg, nil
	}
	raw, err := json.Marshal(struct {
		Preset string                 `json:"preset"`
		Roles  map[string]AIRoleRoute `json:"roles"`
	}{cfg.Preset, cfg.Roles})
	if err != nil {
		return AIRouterConfig{}, err
	}
	if _, err := db.ExecContext(ctx, `
		INSERT INTO trading_ai_router (id, config_json, revision, updated_at) VALUES (1, ?, 1, ?)
		ON CONFLICT(id) DO UPDATE SET config_json = excluded.config_json,
			revision = trading_ai_router.revision + 1, updated_at = excluded.updated_at`,
		string(raw), cfg.UpdatedAt); err != nil {
		return AIRouterConfig{}, err
	}
	if err := db.QueryRowContext(ctx, `SELECT revision FROM trading_ai_router WHERE id = 1`).Scan(&cfg.Revision); err != nil {
		return AIRouterConfig{}, err
	}
	return cfg, nil
}

// ClearRouterConfig removes the stored router config (back to legacy single-model routing).
func ClearRouterConfig(ctx context.Context, db *sql.DB) error {
	if db == nil {
		return nil
	}
	_, err := db.ExecContext(ctx, `DELETE FROM trading_ai_router WHERE id = 1`)
	return err
}
