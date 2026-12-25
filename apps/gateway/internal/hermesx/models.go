package hermesx

import (
	"bytes"
	"encoding/json"
	"sort"
	"strings"
)

// ModelEntry is one model advertised by a Hermes profile, flattened across providers.
type ModelEntry struct {
	ID            string `json:"id"`
	Label         string `json:"label"`
	Provider      string `json:"provider"`
	ProviderLabel string `json:"providerLabel"`
	// Unconfigured marks a provider that Hermes lists but that is not logged in (no credentials).
	Unconfigured bool `json:"unconfigured,omitempty"`
}

// ProviderInfo is one provider advertised by a Hermes profile, with or without models.
type ProviderInfo struct {
	Slug       string `json:"slug"`
	Label      string `json:"label"`
	Configured bool   `json:"configured"`
	Models     int    `json:"models"`
}

func providerUnconfigured(po map[string]any) bool {
	auth, hasAuth := po["authenticated"].(bool)
	conf, hasConf := po["configured"].(bool)
	return hasAuth && hasConf && !auth && !conf
}

// ParseProviders lists the providers of a Hermes model inventory body, including providers that
// have no models (for example a subscription provider whose login expired).
func ParseProviders(body []byte) []ProviderInfo {
	var root map[string]any
	if json.Unmarshal(body, &root) != nil {
		return nil
	}
	var out []ProviderInfo
	count := func(po map[string]any) int {
		n := 0
		for _, key := range []string{"models", "curated_models"} {
			if arr, ok := po[key].([]any); ok {
				n += len(arr)
			}
		}
		return n
	}
	switch provs := root["providers"].(type) {
	case []any:
		for _, p := range provs {
			po, ok := p.(map[string]any)
			if !ok {
				continue
			}
			slug := firstStr(po, "slug", "id", "provider", "name")
			if slug == "" {
				continue
			}
			label := firstStr(po, "label", "display_name", "name")
			if label == "" {
				label = slug
			}
			out = append(out, ProviderInfo{Slug: slug, Label: label, Configured: !providerUnconfigured(po), Models: count(po)})
		}
	case map[string]any:
		slugs := make([]string, 0, len(provs))
		for slug := range provs {
			slugs = append(slugs, slug)
		}
		sort.Strings(slugs)
		for _, slug := range slugs {
			po, ok := provs[slug].(map[string]any)
			if !ok {
				out = append(out, ProviderInfo{Slug: slug, Label: slug, Configured: true})
				continue
			}
			label := firstStr(po, "label", "name")
			if label == "" {
				label = slug
			}
			out = append(out, ProviderInfo{Slug: slug, Label: label, Configured: !providerUnconfigured(po), Models: count(po)})
		}
	}
	return out
}

const maxListedModels = 5000

func jsonStr(v any) string {
	s, _ := v.(string)
	return strings.TrimSpace(s)
}

func firstStr(m map[string]any, keys ...string) string {
	for _, k := range keys {
		if s := jsonStr(m[k]); s != "" {
			return s
		}
	}
	return ""
}

func modelFromAny(v any, provider, providerLabel string) (ModelEntry, bool) {
	switch x := v.(type) {
	case string:
		id := strings.TrimSpace(x)
		return ModelEntry{ID: id, Label: id, Provider: provider, ProviderLabel: providerLabel}, id != ""
	case map[string]any:
		id := firstStr(x, "id", "model", "name")
		if id == "" {
			return ModelEntry{}, false
		}
		label := firstStr(x, "label", "display_name", "name")
		if label == "" {
			label = id
		}
		return ModelEntry{ID: id, Label: label, Provider: provider, ProviderLabel: providerLabel}, true
	}
	return ModelEntry{}, false
}

// ParseModelList flattens a Hermes model inventory body (GET /api/model/options, optionally with
// the gateway-added "v1Models" key, or a plain OpenAI-style GET /v1/models body) into one list.
// Nothing is dropped: providers that are not configured are still listed, entries are only
// deduplicated by (provider, id), and the order of the upstream response is kept.
func ParseModelList(body []byte) []ModelEntry {
	dec := json.NewDecoder(bytes.NewReader(body))
	var root map[string]any
	if dec.Decode(&root) != nil {
		return nil
	}
	var out []ModelEntry
	seen := map[string]bool{}
	add := func(e ModelEntry) {
		if e.ID == "" || len(out) >= maxListedModels {
			return
		}
		k := e.Provider + "\x00" + e.ID
		if seen[k] {
			return
		}
		seen[k] = true
		out = append(out, e)
	}
	addProvider := func(slug, label string, po map[string]any) {
		if label == "" {
			label = slug
		}
		unconf := providerUnconfigured(po)
		for _, key := range []string{"models", "curated_models"} {
			if arr, ok := po[key].([]any); ok {
				for _, m := range arr {
					if e, ok := modelFromAny(m, slug, label); ok {
						e.Unconfigured = unconf
						add(e)
					}
				}
			}
		}
	}
	switch provs := root["providers"].(type) {
	case []any:
		for _, p := range provs {
			po, ok := p.(map[string]any)
			if !ok {
				continue
			}
			slug := firstStr(po, "slug", "id", "provider", "name")
			if slug == "" {
				continue
			}
			addProvider(slug, firstStr(po, "label", "display_name", "name"), po)
		}
	case map[string]any:
		slugs := make([]string, 0, len(provs))
		for slug := range provs {
			slugs = append(slugs, slug)
		}
		sort.Strings(slugs)
		for _, slug := range slugs {
			switch po := provs[slug].(type) {
			case map[string]any:
				addProvider(slug, firstStr(po, "label", "name"), po)
			case []any:
				addProvider(slug, slug, map[string]any{"models": po})
			}
		}
	}
	for _, key := range []string{"data", "v1Models"} {
		arr, ok := root[key].([]any)
		if !ok {
			continue
		}
		for _, m := range arr {
			e, ok := modelFromAny(m, "", "Hermes")
			if !ok {
				continue
			}
			// A model already advertised by any provider is not repeated under the generic group.
			dup := false
			for _, o := range out {
				if o.ID == e.ID {
					dup = true
					break
				}
			}
			if !dup {
				add(e)
			}
		}
	}
	return out
}

// mergeV1Models adds the ids advertised by GET /v1/models to a /api/model/options body under the
// "v1Models" key, so models that only the OpenAI-compatible listing knows about are not lost.
func mergeV1Models(optionsBody, v1Body []byte) []byte {
	var v1 struct {
		Data []json.RawMessage `json:"data"`
	}
	if json.Unmarshal(v1Body, &v1) != nil || len(v1.Data) == 0 {
		return optionsBody
	}
	var root map[string]json.RawMessage
	if json.Unmarshal(optionsBody, &root) != nil || root == nil {
		return optionsBody
	}
	arr, err := json.Marshal(v1.Data)
	if err != nil {
		return optionsBody
	}
	root["v1Models"] = arr
	out, err := json.Marshal(root)
	if err != nil {
		return optionsBody
	}
	return out
}
