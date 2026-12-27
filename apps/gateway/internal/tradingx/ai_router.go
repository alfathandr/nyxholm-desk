package tradingx

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"
)

// Single router model entry representing the selected Hermes profile's built-in default model.
const (
	ModelHermesDefault = "hermes_default"
	ModelCustom        = ModelHermesDefault
)

// Reasoning effort levels understood by the router (default = inherit Hermes profile setting).
const (
	EffortDefault  = "default"
	EffortThinking = "thinking"
	EffortLow      = "low"
	EffortMedium   = "medium"
	EffortHigh     = "high"
	EffortXHigh    = "xhigh"
)

// Quota family for the single Hermes profile model.
const (
	QuotaFamilyHermes = "hermes"
	QuotaFamilyCustom = QuotaFamilyHermes
)

// Task roles served by the AI bridge (all share the single Hermes profile default model).
const (
	RoleFastScannerAndGuard     = "fast_scanner_and_guard"
	RoleSessionGameplanAndFlip  = "session_gameplan_and_flip"
	RoleDeepAuditAndReeval      = "deep_audit_and_reeval"
	RoleDailyResearchJournal    = "daily_research_journal"
	RoleBacktradeReplayAgent    = "backtrade_replay_agent"
	RoleWhatsAppMessageComposer = "whatsapp_message_composer"
)

// Single router preset: always use the Hermes profile's default model.
const (
	PresetHermesDefault = "hermes_default"
	PresetLegacySingle  = PresetHermesDefault
	PresetCustom        = PresetHermesDefault
)

// Router transports.
const (
	RouterTransportInherit = ""
	RouterTransportHermes  = AIModeHermes
)

const (
	routerMaxTimeoutSeconds    = 600
	routerLegacyTimeoutSeconds = 90
)

// ErrInvalidRouterConfig indicates an invalid router configuration.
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

// AIRoleRoute is the single-model route (Hermes profile default model, no multi-model chain).
type AIRoleRoute struct {
	PrimaryModel   string `json:"primaryModel"`
	PrimaryEffort  string `json:"primaryEffort"`
	TimeoutSeconds int    `json:"timeoutSeconds"`
	Transport      string `json:"transport,omitempty"`
}

// AIRouterPreset is a named router configuration.
type AIRouterPreset struct {
	ID    string                 `json:"id"`
	Label string                 `json:"label"`
	Roles map[string]AIRoleRoute `json:"roles"`
}

// AIRouterConfig is the single-model router configuration.
type AIRouterConfig struct {
	Configured     bool                   `json:"configured"`
	Preset         string                 `json:"preset"`
	TimeoutSeconds int                    `json:"timeoutSeconds"`
	Roles          map[string]AIRoleRoute `json:"roles"`
	Revision       int64                  `json:"revision"`
	UpdatedAt      int64                  `json:"updatedAt"`
}

var routerCatalog = []AIRouterModel{
	{
		ID:            ModelHermesDefault,
		Label:         "Model Bawaan Hermes",
		ShortLabel:    "Model Bawaan Hermes",
		Efforts:       []string{EffortDefault},
		DefaultEffort: EffortDefault,
		QuotaFamily:   QuotaFamilyHermes,
	},
}

var routerRoles = []AIRouterRole{
	{ID: RoleFastScannerAndGuard, Index: 1, Label: "Fast Scanner & Guard", Description: "Pemindaian cepat setiap siklus dan penjaga posisi terbuka."},
	{ID: RoleSessionGameplanAndFlip, Index: 2, Label: "Session Gameplan & Flip", Description: "Rencana sesi dan keputusan flip arah."},
	{ID: RoleDeepAuditAndReeval, Index: 3, Label: "Deep Audit", Description: "Audit mendalam dan evaluasi ulang posisi."},
	{ID: RoleDailyResearchJournal, Index: 4, Label: "Daily Research Journal", Description: "Riset harian dan jurnal trading."},
	{ID: RoleBacktradeReplayAgent, Index: 5, Label: "Backtrade Replay", Description: "Replay dan evaluasi transaksi historis."},
	{ID: RoleWhatsAppMessageComposer, Index: 6, Label: "WhatsApp Composer", Description: "Penyusun pesan WhatsApp (formatter deterministik di sisi pemanggil)."},
}

var defaultRoleTimeouts = map[string]int{
	RoleFastScannerAndGuard:     45,
	RoleSessionGameplanAndFlip:  90,
	RoleDeepAuditAndReeval:      180,
	RoleDailyResearchJournal:    240,
	RoleBacktradeReplayAgent:    45,
	RoleWhatsAppMessageComposer: 4,
}

func defaultTimeoutForRole(role string) int {
	if t, ok := defaultRoleTimeouts[role]; ok && t > 0 {
		return t
	}
	return routerLegacyTimeoutSeconds
}

// AIRouterCatalog returns a copy of the single-model router catalog.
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
	if strings.EqualFold(strings.TrimSpace(id), "custom") {
		id = ModelHermesDefault
	}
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

func singleDefaultRoles(timeoutOverride int) map[string]AIRoleRoute {
	roles := make(map[string]AIRoleRoute, len(routerRoles))
	for _, r := range routerRoles {
		t := defaultTimeoutForRole(r.ID)
		if timeoutOverride > 0 && r.ID != RoleWhatsAppMessageComposer {
			t = timeoutOverride
		}
		roles[r.ID] = AIRoleRoute{
			PrimaryModel:   ModelHermesDefault,
			PrimaryEffort:  EffortDefault,
			TimeoutSeconds: t,
		}
	}
	return roles
}

// AIRouterPresets returns the single built-in preset (Hermes default model).
func AIRouterPresets() []AIRouterPreset {
	return []AIRouterPreset{
		{
			ID:    PresetHermesDefault,
			Label: "Model Bawaan Hermes",
			Roles: singleDefaultRoles(0),
		},
	}
}

// LookupRouterPreset returns a preset by id.
func LookupRouterPreset(id string) (AIRouterPreset, bool) {
	id = strings.TrimSpace(id)
	if id == "legacy_single" || id == "custom" {
		id = PresetHermesDefault
	}
	for _, p := range AIRouterPresets() {
		if p.ID == id {
			return p, true
		}
	}
	return AIRouterPreset{}, false
}

// SingleRouterConfig builds the canonical single-model configuration using Hermes's built-in default model.
func SingleRouterConfig(timeoutSeconds int) AIRouterConfig {
	effTimeout := timeoutSeconds
	if effTimeout <= 0 {
		effTimeout = routerLegacyTimeoutSeconds
	}
	return AIRouterConfig{
		Configured:     false,
		Preset:         PresetHermesDefault,
		TimeoutSeconds: effTimeout,
		Roles:          singleDefaultRoles(timeoutSeconds),
	}
}

// LegacyRouterConfig returns SingleRouterConfig with default per-role timeouts.
func LegacyRouterConfig() AIRouterConfig {
	return SingleRouterConfig(0)
}

// RouterConfigFromPreset builds a single-model router config from the preset id.
func RouterConfigFromPreset(id string) (AIRouterConfig, error) {
	p, ok := LookupRouterPreset(strings.TrimSpace(id))
	if !ok {
		return AIRouterConfig{}, fmt.Errorf("%w: unknown preset %q", ErrInvalidRouterConfig, id)
	}
	return ValidateRouterConfig(AIRouterConfig{Configured: false, Preset: p.ID, Roles: p.Roles})
}

// CustomSlotPrefix is kept for ParseModelRef hygiene only; custom model overrides are no longer routed.
const CustomSlotPrefix = "custom:"

// SplitCustomSlot splits a "custom:<id>" prefix if present.
func SplitCustomSlot(model string) (string, bool) {
	id, ok := strings.CutPrefix(strings.TrimSpace(model), CustomSlotPrefix)
	return id, ok && id != ""
}

// ValidateRoleRoute normalizes a role route onto the single Hermes default model while validating timeout & transport.
func ValidateRoleRoute(in AIRoleRoute) (AIRoleRoute, error) {
	pm := strings.ToLower(strings.TrimSpace(in.PrimaryModel))
	if pm != "" && pm != ModelHermesDefault && pm != "custom" {
		return AIRoleRoute{}, fmt.Errorf("%w: multi-model routing is disabled; only %q (Hermes default model) is supported", ErrInvalidRouterConfig, ModelHermesDefault)
	}
	pe := strings.ToLower(strings.TrimSpace(in.PrimaryEffort))
	if pe == "" {
		pe = EffortDefault
	}
	if pe != EffortDefault {
		return AIRoleRoute{}, fmt.Errorf("%w: effort override %q is disabled; reasoning effort follows the Hermes profile", ErrInvalidRouterConfig, pe)
	}
	timeout := in.TimeoutSeconds
	if timeout < 1 || timeout > routerMaxTimeoutSeconds {
		return AIRoleRoute{}, fmt.Errorf("%w: timeoutSeconds must be between 1 and %d", ErrInvalidRouterConfig, routerMaxTimeoutSeconds)
	}
	tr := strings.ToLower(strings.TrimSpace(in.Transport))
	switch tr {
	case RouterTransportInherit, RouterTransportHermes:
	default:
		return AIRoleRoute{}, fmt.Errorf("%w: transport must be '' or 'hermes'", ErrInvalidRouterConfig)
	}
	return AIRoleRoute{
		PrimaryModel:   ModelHermesDefault,
		PrimaryEffort:  EffortDefault,
		TimeoutSeconds: timeout,
		Transport:      tr,
	}, nil
}

const retiredRouterRole = "position_guardian"

// ValidateRouterConfig validates a single-model router config (every role uses Hermes default model).
func ValidateRouterConfig(in AIRouterConfig) (AIRouterConfig, error) {
	preset := strings.TrimSpace(in.Preset)
	if preset == "" || preset == "legacy_single" || preset == "custom" {
		preset = PresetHermesDefault
	}
	if preset != PresetHermesDefault {
		return AIRouterConfig{}, fmt.Errorf("%w: unknown preset %q", ErrInvalidRouterConfig, in.Preset)
	}
	if in.TimeoutSeconds < 0 || in.TimeoutSeconds > routerMaxTimeoutSeconds {
		return AIRouterConfig{}, fmt.Errorf("%w: timeoutSeconds must be between 1 and %d", ErrInvalidRouterConfig, routerMaxTimeoutSeconds)
	}
	out := SingleRouterConfig(in.TimeoutSeconds)
	out.Configured = in.Configured
	out.Preset = PresetHermesDefault
	out.Revision = in.Revision
	out.UpdatedAt = in.UpdatedAt

	for id := range in.Roles {
		if _, ok := LookupRouterRole(id); !ok && id != retiredRouterRole {
			return AIRouterConfig{}, fmt.Errorf("%w: unknown role %q", ErrInvalidRouterConfig, id)
		}
	}
	for _, r := range routerRoles {
		rr, ok := in.Roles[r.ID]
		if !ok {
			continue
		}
		if rr.TimeoutSeconds == 0 {
			rr.TimeoutSeconds = out.Roles[r.ID].TimeoutSeconds
		}
		v, err := ValidateRoleRoute(rr)
		if err != nil {
			return AIRouterConfig{}, fmt.Errorf("%s: %w", r.ID, err)
		}
		out.Roles[r.ID] = v
	}
	return out, nil
}

// LoadRouterConfig reads stored timeout overrides if any, always enforcing the single Hermes default model.
// Old multi-model rows stored before simplification gracefully coerce to Hermes default model while keeping valid timeouts.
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
	var stored struct {
		TimeoutSeconds int                    `json:"timeoutSeconds"`
		Roles          map[string]AIRoleRoute `json:"roles"`
	}
	if err := json.Unmarshal([]byte(raw), &stored); err != nil {
		return LegacyRouterConfig(), nil
	}
	cfg := SingleRouterConfig(stored.TimeoutSeconds)
	cfg.Configured = true
	for _, r := range routerRoles {
		if rr, ok := stored.Roles[r.ID]; ok && rr.TimeoutSeconds >= 1 && rr.TimeoutSeconds <= routerMaxTimeoutSeconds {
			cur := cfg.Roles[r.ID]
			cur.TimeoutSeconds = rr.TimeoutSeconds
			cfg.Roles[r.ID] = cur
		}
	}
	cfg.Revision, cfg.UpdatedAt = rev, updated
	return cfg, nil
}

// SaveRouterConfig validates and persists single-model timeout config, bumping the revision.
func SaveRouterConfig(ctx context.Context, db *sql.DB, in AIRouterConfig) (AIRouterConfig, error) {
	cfg, err := ValidateRouterConfig(in)
	if err != nil {
		return AIRouterConfig{}, err
	}
	cfg.Configured = true
	cfg.UpdatedAt = time.Now().Unix()
	if db == nil {
		cfg.Revision = in.Revision + 1
		return cfg, nil
	}
	raw, err := json.Marshal(struct {
		Preset         string                 `json:"preset"`
		TimeoutSeconds int                    `json:"timeoutSeconds,omitempty"`
		Roles          map[string]AIRoleRoute `json:"roles"`
	}{cfg.Preset, cfg.TimeoutSeconds, cfg.Roles})
	if err != nil {
		return AIRouterConfig{}, err
	}
	if _, err := db.ExecContext(ctx, `
		INSERT INTO trading_ai_router (id, config_json, revision, updated_at) VALUES (1, $1, 1, $2)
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

// ClearRouterConfig removes the stored router config (resets timeouts to defaults).
func ClearRouterConfig(ctx context.Context, db *sql.DB) error {
	if db == nil {
		return nil
	}
	_, err := db.ExecContext(ctx, `DELETE FROM trading_ai_router WHERE id = 1`)
	return err
}
