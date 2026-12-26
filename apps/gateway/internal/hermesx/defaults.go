package hermesx

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"strings"
)

const runtimeDefaultsKey = "runtime_defaults"

// RuntimeDefaults contains shared, non-secret model settings for Hermes profiles.
// Empty fields inherit the profile's settings.
type RuntimeDefaults struct {
	Provider        string `json:"provider"`
	Model           string `json:"model"`
	ReasoningEffort string `json:"reasoningEffort"`
	ServiceTier     string `json:"serviceTier"`
}

func (s *Service) GetRuntimeDefaults(ctx context.Context) (RuntimeDefaults, error) {
	var defaults RuntimeDefaults
	var raw string
	err := s.DB.QueryRowContext(ctx, "SELECT value FROM hermes_settings WHERE key=$1", runtimeDefaultsKey).Scan(&raw)
	if errors.Is(err, sql.ErrNoRows) {
		return defaults, nil
	}
	if err != nil {
		return defaults, err
	}
	err = json.Unmarshal([]byte(raw), &defaults)
	return defaults, err
}

func (s *Service) SetRuntimeDefaults(ctx context.Context, defaults RuntimeDefaults) (RuntimeDefaults, error) {
	defaults.Provider = strings.TrimSpace(defaults.Provider)
	defaults.Model = strings.TrimSpace(defaults.Model)
	if len(defaults.Provider) > 80 || len(defaults.Model) > 160 ||
		strings.ContainsAny(defaults.Provider+defaults.Model, "\r\n\x00") ||
		!effOK[defaults.ReasoningEffort] || !tierOK[defaults.ServiceTier] {
		return RuntimeDefaults{}, ErrBadConfig
	}
	raw, err := json.Marshal(defaults)
	if err != nil {
		return RuntimeDefaults{}, err
	}
	_, err = s.DB.ExecContext(ctx, `INSERT INTO hermes_settings(key,value,updated_at) VALUES($1,$2,$3)
		ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at`,
		runtimeDefaultsKey, string(raw), s.Now().UnixMilli())
	return defaults, err
}

func (d RuntimeDefaults) resolve(profile Profile, slug string, in ChatStreamRequest) (string, string, map[string]any) {
	model, provider := profile.DefaultModel, profile.DefaultProvider
	// Setting a model starts a new model/provider pair. A provider on its own
	// overrides only the provider.
	if d.Model != "" {
		model, provider = d.Model, d.Provider
	} else if d.Provider != "" {
		provider = d.Provider
	}
	if requested := strings.TrimSpace(in.Model); requested != "" {
		model, provider = requested, strings.TrimSpace(in.Provider)
	} else if requested := strings.TrimSpace(in.Provider); requested != "" {
		provider = requested
	}
	if model == "" {
		model = defaultProfileModel(slug)
	}

	effort, tier := d.ReasoningEffort, d.ServiceTier
	if effort == "" {
		effort = profile.ReasoningEffort
	}
	if tier == "" {
		tier = profile.ServiceTier
	}
	opts := make(map[string]any, len(in.ModelOptions)+2)
	for key, value := range in.ModelOptions {
		opts[key] = value
	}
	_, hasEffort := opts["reasoning_effort"]
	_, hasReasoning := opts["reasoning"]
	if !hasEffort && !hasReasoning && effort != "" {
		if effort == "off" {
			opts["reasoning"] = map[string]any{"enabled": false}
		} else {
			opts["reasoning_effort"] = effort
		}
	}
	if _, ok := opts["service_tier"]; !ok && tier != "" {
		opts["service_tier"] = tier
	}
	return model, provider, opts
}
