package tradingx

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"regexp"
	"strings"
	"time"
)

// Supported Trading AI runtime modes.
const (
	AIModeHermes = "hermes"
)

// AIConfig persists the active AI backend for XAU/USD Live Chat and On-Demand Bot Layer 2.
type AIConfig struct {
	Mode            string `json:"mode"`            // "hermes"
	HermesProfileID string `json:"hermesProfileId"` // stored Hermes profile ID ("" = default profile)
	HermesModel     string `json:"hermesModel"`     // optional model override
	HermesProvider  string `json:"hermesProvider"`  // optional provider paired with HermesModel ("" = profile default)
	UpdatedAt       int64  `json:"updatedAt"`       // unix seconds
}

// AIMessage represents one turn in a Trading AI conversation.
type AIMessage struct {
	Role    string `json:"role"`
	Content string `json:"content"`
}

var (
	// ErrInvalidAIConfig indicates invalid Trading AI configuration parameters.
	ErrInvalidAIConfig = errors.New("tradingx: invalid ai config")

	safeModelRe = regexp.MustCompile(`^[A-Za-z0-9._:/@-]{1,120}$`)
)

// DefaultAIConfig returns the baseline configuration (Hermes default profile).
func DefaultAIConfig() AIConfig {
	return AIConfig{
		Mode: AIModeHermes,
	}
}

// ValidateAIConfig normalizes and strictly validates an AIConfig before saving or execution.
func ValidateAIConfig(in AIConfig) (AIConfig, error) {
	cfg := AIConfig{
		Mode:            strings.ToLower(strings.TrimSpace(in.Mode)),
		HermesProfileID: strings.TrimSpace(in.HermesProfileID),
		HermesModel:     strings.TrimSpace(in.HermesModel),
		HermesProvider:  strings.TrimSpace(in.HermesProvider),
		UpdatedAt:       in.UpdatedAt,
	}
	if cfg.Mode == "" {
		cfg.Mode = AIModeHermes
	}
	if cfg.Mode != AIModeHermes {
		return AIConfig{}, fmt.Errorf("%w: mode must be 'hermes'", ErrInvalidAIConfig)
	}
	if len(cfg.HermesProfileID) > 120 {
		return AIConfig{}, fmt.Errorf("%w: hermesProfileId too long", ErrInvalidAIConfig)
	}
	if cfg.HermesModel != "" && !safeModelRe.MatchString(cfg.HermesModel) {
		return AIConfig{}, fmt.Errorf("%w: invalid hermesModel", ErrInvalidAIConfig)
	}
	if cfg.HermesProvider != "" && !safeModelRe.MatchString(cfg.HermesProvider) {
		return AIConfig{}, fmt.Errorf("%w: invalid hermesProvider", ErrInvalidAIConfig)
	}
	if cfg.HermesModel == "" {
		cfg.HermesProvider = ""
	}
	return cfg, nil
}

// LoadAIConfig reads the singleton Trading AI configuration from SQLite (or defaults if unset).
func LoadAIConfig(ctx context.Context, db *sql.DB) (AIConfig, error) {
	if db == nil {
		return DefaultAIConfig(), nil
	}
	var cfg AIConfig
	err := db.QueryRowContext(ctx, `
		SELECT mode, hermes_profile_id, hermes_model, hermes_provider, updated_at
		FROM trading_ai_config WHERE id = 1`,
	).Scan(
		&cfg.Mode, &cfg.HermesProfileID, &cfg.HermesModel, &cfg.HermesProvider, &cfg.UpdatedAt,
	)
	if errors.Is(err, sql.ErrNoRows) {
		return DefaultAIConfig(), nil
	}
	if err != nil {
		return DefaultAIConfig(), err
	}
	return cfg, nil
}

// ForgetHermesProfile puts Trading AI back on the default profile when the chosen one was deleted.
func ForgetHermesProfile(ctx context.Context, db *sql.DB, id string) error {
	_, err := db.ExecContext(ctx, `UPDATE trading_ai_config
		SET hermes_profile_id='', hermes_model='', hermes_provider='' WHERE hermes_profile_id=$1`, id)
	return err
}

// SaveAIConfig validates and persists the singleton Trading AI configuration.
func SaveAIConfig(ctx context.Context, db *sql.DB, in AIConfig) (AIConfig, error) {
	cfg, err := ValidateAIConfig(in)
	if err != nil {
		return AIConfig{}, err
	}
	cfg.UpdatedAt = time.Now().Unix()
	if db == nil {
		return cfg, nil
	}
	_, err = db.ExecContext(ctx, `
		INSERT INTO trading_ai_config (
			id, mode, hermes_profile_id, hermes_model, hermes_provider, updated_at
		) VALUES (1, $1, $2, $3, $4, $5)
		ON CONFLICT(id) DO UPDATE SET
			mode = excluded.mode,
			hermes_profile_id = excluded.hermes_profile_id,
			hermes_model = excluded.hermes_model,
			hermes_provider = excluded.hermes_provider,
			updated_at = excluded.updated_at`,
		cfg.Mode, cfg.HermesProfileID, cfg.HermesModel, cfg.HermesProvider, cfg.UpdatedAt,
	)
	if err != nil {
		return AIConfig{}, err
	}
	return cfg, nil
}

// CLI extra-args placeholders substituted by the AI model router.
const (
	CLIPlaceholderModel  = "{{model}}"
	CLIPlaceholderEffort = "{{effort}}"
)

var safeEffortRe = regexp.MustCompile(`^[a-z]{1,16}$`)
