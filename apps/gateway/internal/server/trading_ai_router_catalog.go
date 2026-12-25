package server

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/hermesx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

// routerModelEntry is one Hermes model plus the profile that advertises it.
type routerModelEntry struct {
	hermesx.ModelEntry
	ProfileID string `json:"profileId,omitempty"`
}

// routerProviderEntry is one Hermes provider plus the profile where it is (best) available.
type routerProviderEntry struct {
	hermesx.ProviderInfo
	ProfileID string `json:"profileId,omitempty"`
}

type tradingHermesModelsResponse struct {
	Available bool                  `json:"available"`
	ProfileID string                `json:"profileId,omitempty"`
	Profile   string                `json:"profile,omitempty"`
	Models    []routerModelEntry    `json:"models"`
	Providers []routerProviderEntry `json:"providers"`
	Detail    string                `json:"detail,omitempty"`
}

// routerCatalog reads the model inventory of the given Hermes profiles in parallel and merges it:
// models are deduplicated by (provider, id), providers by slug (a configured profile wins). The
// first profile listed keeps priority, so the Trading profile's view comes first.
func (f *Features) routerCatalog(ctx context.Context, profileIDs []string, refresh bool) ([]routerModelEntry, []routerProviderEntry, bool) {
	bodies := make([][]byte, len(profileIDs))
	var wg sync.WaitGroup
	for i, id := range profileIDs {
		wg.Add(1)
		go func(i int, id string) {
			defer wg.Done()
			if _, body, err := f.Hermes.Models(ctx, id, refresh); err == nil {
				bodies[i] = body
			}
		}(i, id)
	}
	wg.Wait()

	models := []routerModelEntry{}
	providers := []routerProviderEntry{}
	seenModel := map[string]bool{}
	provIdx := map[string]int{}
	ok := false
	for i, body := range bodies {
		if body == nil {
			continue
		}
		ok = true
		pid := profileIDs[i]
		for _, m := range hermesx.ParseModelList(body) {
			k := m.Provider + "\x00" + m.ID
			if seenModel[k] {
				continue
			}
			seenModel[k] = true
			models = append(models, routerModelEntry{ModelEntry: m, ProfileID: pid})
		}
		for _, p := range hermesx.ParseProviders(body) {
			key := strings.ToLower(p.Slug)
			if idx, exists := provIdx[key]; exists {
				if !providers[idx].Configured && p.Configured {
					providers[idx] = routerProviderEntry{ProviderInfo: p, ProfileID: pid}
				}
				continue
			}
			provIdx[key] = len(providers)
			providers = append(providers, routerProviderEntry{ProviderInfo: p, ProfileID: pid})
		}
	}
	return models, providers, ok
}

// routerProfileIDs returns the Trading profile first, then every other Hermes profile.
func (f *Features) routerProfileIDs(ctx context.Context, first string) []string {
	ids := []string{first}
	if all, err := f.Hermes.List(ctx); err == nil {
		for _, p := range all {
			if p.ID != first {
				ids = append(ids, p.ID)
			}
		}
	}
	return ids
}

func toCatalog(models []routerModelEntry, providers []routerProviderEntry) ([]tradingx.CatalogModel, []tradingx.CatalogProvider) {
	cm := make([]tradingx.CatalogModel, 0, len(models))
	for _, m := range models {
		cm = append(cm, tradingx.CatalogModel{Provider: m.Provider, ID: m.ID, ProfileID: m.ProfileID})
	}
	cp := make([]tradingx.CatalogProvider, 0, len(providers))
	for _, p := range providers {
		cp = append(cp, tradingx.CatalogProvider{Slug: p.Slug, Label: p.Label, Configured: p.Configured, ProfileID: p.ProfileID})
	}
	return cm, cp
}

// serveTradingHermesModels lists every model Hermes advertises, so the router and engine panels can
// offer all of them like the Hermes page does. Without a "profile" query the models of all Hermes
// profiles are merged (the Trading profile first), so a provider logged in on any profile shows up.
// With "profile" only that profile is read. Failures degrade to an empty list with a detail.
func (f *Features) serveTradingHermesModels(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	out := tradingHermesModelsResponse{Models: []routerModelEntry{}, Providers: []routerProviderEntry{}}
	profileID := strings.TrimSpace(r.URL.Query().Get("profile"))
	explicit := profileID != ""
	if !explicit {
		cfg, err := tradingx.LoadAIConfig(ctx, f.St.DB)
		if err != nil {
			problem.Write(w, r, http.StatusInternalServerError, "internal", "Failed to load Trading AI configuration")
			return
		}
		profileID = cfg.HermesProfileID
	}
	prof, ok := f.resolveTradingHermesProfile(ctx, profileID)
	if !ok {
		out.Detail = "no hermes profile configured"
		writeJSON(w, http.StatusOK, out)
		return
	}
	out.ProfileID, out.Profile = prof.ID, prof.Name
	ids := []string{prof.ID}
	if !explicit {
		ids = f.routerProfileIDs(ctx, prof.ID)
	}
	models, providers, ok := f.routerCatalog(ctx, ids, r.URL.Query().Get("refresh") == "1")
	if !ok {
		out.Detail = "hermes model list unavailable"
		writeJSON(w, http.StatusOK, out)
		return
	}
	out.Available, out.Models, out.Providers = true, models, providers
	w.Header().Set("Cache-Control", "private, no-store")
	writeJSON(w, http.StatusOK, out)
}

// serveTradingValidateModel checks a manual model id ("provider/model" or a bare id) against the
// Hermes catalog and says which provider and profile would serve it. The catalog is a suggestion:
// an unlisted model is accepted and only flagged. Only a malformed id is rejected.
func (f *Features) serveTradingValidateModel(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	var in struct {
		Model    string `json:"model"`
		Provider string `json:"provider"`
	}
	if err := json.NewDecoder(io.LimitReader(r.Body, 4<<10)).Decode(&in); err != nil {
		problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
		return
	}
	var models []routerModelEntry
	var providers []routerProviderEntry
	tradingID := ""
	if cfg, err := tradingx.LoadAIConfig(ctx, f.St.DB); err == nil {
		tradingID = cfg.HermesProfileID
	}
	if prof, ok := f.resolveTradingHermesProfile(ctx, tradingID); ok {
		tradingID = prof.ID
		cctx, cancel := context.WithTimeout(ctx, 10*time.Second)
		models, providers, _ = f.routerCatalog(cctx, f.routerProfileIDs(cctx, prof.ID), false)
		cancel()
	}
	cm, cp := toCatalog(models, providers)
	res, err := tradingx.ResolveModelRef(in.Model, in.Provider, cm, cp)
	if err != nil {
		problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, err.Error())
		return
	}
	if res.ProfileID == tradingID {
		res.ProfileID = "" // the Trading profile is the default and needs no explicit routing
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "catalogAvailable": len(models) > 0, "resolved": res})
}

// resolveRouterSlots fills provider and profile of custom slots from the Hermes catalog so a model
// picked or typed as "provider/model" is sent to Hermes with its provider. Best effort: with no
// catalog the slots stay as typed.
func (f *Features) resolveRouterSlots(ctx context.Context, cfg *tradingx.AIRouterConfig, tradingProfileID string) {
	if f.Hermes == nil {
		return
	}
	prof, ok := f.resolveTradingHermesProfile(ctx, tradingProfileID)
	if !ok {
		return
	}
	cctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	models, providers, ok := f.routerCatalog(cctx, f.routerProfileIDs(cctx, prof.ID), false)
	if !ok {
		return
	}
	cm, cp := toCatalog(models, providers)
	fix := func(model, provider, profile *string) {
		id, isCustom := tradingx.SplitCustomSlot(*model)
		if !isCustom {
			return
		}
		res, err := tradingx.ResolveModelRef(id, *provider, cm, cp)
		if err != nil {
			return
		}
		*model = tradingx.CustomSlotPrefix + res.Model
		*provider = res.Provider
		if *profile == "" && res.ProfileID != "" && res.ProfileID != prof.ID {
			*profile = res.ProfileID
		}
	}
	for id, rr := range cfg.Roles {
		fix(&rr.PrimaryModel, &rr.PrimaryProvider, &rr.PrimaryProfileID)
		fix(&rr.Fallback1Model, &rr.Fallback1Provider, &rr.Fallback1ProfileID)
		fix(&rr.Fallback2Model, &rr.Fallback2Provider, &rr.Fallback2ProfileID)
		cfg.Roles[id] = rr
	}
}

// probeRouterTarget answers "is the Hermes agent alive, and is this provider/model served?" with
// evidence, not a guess: a model-less health call plus a catalog lookup.
func (f *Features) probeRouterTarget(ctx context.Context, base tradingx.AIConfig, profileID, provider, model string) *tradingAIRouterProbe {
	if f.Hermes == nil {
		return nil
	}
	if strings.TrimSpace(profileID) == "" {
		profileID = base.HermesProfileID
	}
	prof, ok := f.resolveTradingHermesProfile(ctx, profileID)
	if !ok {
		return nil
	}
	pctx, cancel := context.WithTimeout(ctx, 12*time.Second)
	defer cancel()
	probe := &tradingAIRouterProbe{ProfileID: prof.ID, Profile: prof.Name, Provider: provider}
	started := time.Now()
	tr, err := f.Hermes.Test(pctx, prof.ID)
	probe.LatencyMs = int(time.Since(started).Milliseconds())
	if err != nil {
		probe.Error = err.Error()
	} else {
		probe.Reachable, probe.Error = tr.OK, tr.Error
		if tr.LatencyMs > 0 {
			probe.LatencyMs = tr.LatencyMs
		}
	}
	if probe.Reachable && provider != "" {
		models, providers, ok := f.routerCatalog(pctx, []string{prof.ID}, false)
		if ok {
			cm, cp := toCatalog(models, providers)
			if res, err := tradingx.ResolveModelRef(model, provider, cm, cp); err == nil {
				probe.Configured, probe.InCatalog = &res.Configured, &res.Known
			}
		}
	}
	return probe
}
