package hermesx

import (
	"context"
	"errors"
)

// ProvisionProfile loads a server-only profile and reuses its existing Nyxholm ID on key rotation.
// Startup calls it before the gateway accepts requests.
func (s *Service) ProvisionProfile(ctx context.Context, spec Spec) error {
	if err := validateSpec(&spec, true); err != nil {
		return err
	}
	profiles, err := s.List(ctx)
	if err != nil {
		return err
	}
	target := EndpointURL(spec.BaseURL, spec.Slug, "/v1/models", "")
	for _, profile := range profiles {
		slug, err := profileSlug(profile.BaseURL, profile.Slug)
		if err != nil || EndpointURL(profile.BaseURL, slug, "/v1/models", "") != target {
			continue
		}
		if spec.ID != "" {
			return errors.New("multiple stored Hermes profiles match the configured endpoint")
		}
		spec.ID, spec.Name, spec.Description, spec.Color = profile.ID, profile.Name, profile.Description, profile.Color
		spec.IsDefault, spec.SystemPrompt = profile.IsDefault, profile.SystemPrompt
		spec.ReasoningEffort, spec.ServiceTier = profile.ReasoningEffort, profile.ServiceTier
	}
	if spec.ID != "" {
		existing, err := s.loadOne(ctx, spec.ID)
		if err != nil {
			return err
		}
		if existing.key == spec.APIKey && existing.DefaultModel == spec.DefaultModel &&
			existing.DefaultProvider == "" && !existing.AllowPrivate {
			return nil
		}
	}
	_, err = s.Save(ctx, spec)
	return err
}
