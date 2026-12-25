package tradingx

import (
	"fmt"
	"regexp"
	"strings"
)

var providerSlugRe = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`)

// ModelRef is a parsed "provider/model" reference. Provider is empty when the id carries none.
type ModelRef struct {
	Provider string
	Model    string
}

// ParseModelRef parses a manual or slot model id. An optional "custom:" prefix is dropped and the
// id must match the safe character set. A single "provider/model" form is split at the first
// slash; the split is only a hint, because ids such as "anthropic/claude-sonnet-4.6" are also
// valid whole model ids on aggregator providers. ResolveModelRef decides with the catalog.
func ParseModelRef(raw string) (ModelRef, error) {
	id := strings.TrimSpace(raw)
	id = strings.TrimSpace(strings.TrimPrefix(id, CustomSlotPrefix))
	if id == "" {
		return ModelRef{}, fmt.Errorf("%w: model id is empty", ErrInvalidRouterConfig)
	}
	if !safeModelRe.MatchString(id) {
		return ModelRef{}, fmt.Errorf("%w: model id %q has unsupported characters (letters, digits and . _ : / @ - only, max 120)", ErrInvalidRouterConfig, truncateRunes(id, 40))
	}
	if left, right, ok := strings.Cut(id, "/"); ok && left != "" && right != "" && providerSlugRe.MatchString(left) {
		return ModelRef{Provider: left, Model: right}, nil
	}
	return ModelRef{Model: id}, nil
}

// CatalogModel is one model advertised by a Hermes profile, as seen by the router.
type CatalogModel struct {
	Provider  string
	ID        string
	ProfileID string
}

// CatalogProvider is one provider advertised by a Hermes profile.
type CatalogProvider struct {
	Slug       string
	Label      string
	Configured bool // false = the provider is listed but not logged in / no credentials
	ProfileID  string
}

// ResolvedModel is the outcome of ResolveModelRef.
type ResolvedModel struct {
	Provider      string `json:"provider"`
	Model         string `json:"model"`
	ProfileID     string `json:"profileId,omitempty"`
	Known         bool   `json:"known"`         // (provider, model) is in the catalog
	ProviderKnown bool   `json:"providerKnown"` // provider is in the catalog
	Configured    bool   `json:"configured"`    // provider is logged in; true when the provider is unknown
	Message       string `json:"message,omitempty"`
}

func providerBySlug(providers []CatalogProvider, slug string) (CatalogProvider, bool) {
	var found CatalogProvider
	ok := false
	for _, p := range providers {
		if !strings.EqualFold(p.Slug, slug) {
			continue
		}
		if !ok || (!found.Configured && p.Configured) {
			found, ok = p, true
		}
	}
	return found, ok
}

// ResolveModelRef maps a slot model id (and optional explicit provider) onto a concrete
// (provider, model, profile) using the Hermes catalog. The catalog is a suggestion, never a
// whitelist: a model or provider that is not listed is kept as typed and only flagged.
func ResolveModelRef(raw, explicitProvider string, models []CatalogModel, providers []CatalogProvider) (ResolvedModel, error) {
	ref, err := ParseModelRef(raw)
	if err != nil {
		return ResolvedModel{}, err
	}
	out := ResolvedModel{Model: ref.Model}
	whole := strings.TrimPrefix(strings.TrimSpace(raw), CustomSlotPrefix)
	explicitProvider = strings.TrimSpace(explicitProvider)
	switch {
	case explicitProvider != "":
		if !providerSlugRe.MatchString(explicitProvider) {
			return ResolvedModel{}, fmt.Errorf("%w: invalid provider %q", ErrInvalidRouterConfig, truncateRunes(explicitProvider, 40))
		}
		out.Provider = explicitProvider
		out.Model = strings.TrimPrefix(whole, explicitProvider+"/")
	case ref.Provider != "":
		if _, ok := providerBySlug(providers, ref.Provider); ok {
			out.Provider, out.Model = ref.Provider, ref.Model
		} else {
			out.Model = whole
		}
	}
	if out.Provider == "" {
		// A bare id: take the provider that advertises it, preferring a configured one.
		var hit *CatalogModel
		for i := range models {
			m := &models[i]
			if m.ID != out.Model {
				continue
			}
			p, _ := providerBySlug(providers, m.Provider)
			if hit == nil || (p.Configured && !isConfiguredProvider(providers, hit.Provider)) {
				hit = m
			}
		}
		if hit != nil {
			out.Provider = hit.Provider
		}
	}
	for _, m := range models {
		if strings.EqualFold(m.Provider, out.Provider) && m.ID == out.Model {
			out.Known, out.ProfileID = true, m.ProfileID
			break
		}
	}
	if p, ok := providerBySlug(providers, out.Provider); ok && out.Provider != "" {
		out.ProviderKnown, out.Configured = true, p.Configured
		if out.ProfileID == "" {
			out.ProfileID = p.ProfileID
		}
	} else {
		out.Configured = true
	}
	switch {
	case out.ProviderKnown && !out.Configured:
		out.Message = fmt.Sprintf("Provider %q belum dikonfigurasi di Hermes (belum login atau kredensial kosong); panggilan akan gagal sampai provider itu dihubungkan.", out.Provider)
	case out.Provider != "" && !out.ProviderKnown && len(providers) > 0:
		out.Message = fmt.Sprintf("Provider %q tidak ada di katalog Hermes; ID dipakai apa adanya dan diuji lewat Test Call.", out.Provider)
	case !out.Known && len(models) > 0:
		out.Message = "Model belum ada di katalog Hermes; katalog hanya saran, ID tetap dipakai apa adanya."
	}
	return out, nil
}

func isConfiguredProvider(providers []CatalogProvider, slug string) bool {
	p, ok := providerBySlug(providers, slug)
	return ok && p.Configured
}
