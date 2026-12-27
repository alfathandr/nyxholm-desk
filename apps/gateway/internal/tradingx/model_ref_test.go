package tradingx

import (
	"errors"
	"testing"
)

func TestParseModelRef(t *testing.T) {
	cases := []struct {
		in       string
		provider string
		model    string
		bad      bool
	}{
		{in: "claude-sonnet-5-5", model: "claude-sonnet-5-5"},
		{in: "custom:claude-sonnet-5-5", model: "claude-sonnet-5-5"},
		{in: "anthropic/claude-sonnet-5-5", provider: "anthropic", model: "claude-sonnet-5-5"},
		{in: "custom:openrouter/anthropic/claude-sonnet-4.6", provider: "openrouter", model: "anthropic/claude-sonnet-4.6"},
		{in: "brand-new/model-x9", provider: "brand-new", model: "model-x9"},
		{in: "  anthropic/claude-sonnet-5-5  ", provider: "anthropic", model: "claude-sonnet-5-5"},
		{in: "/leading-slash", model: "/leading-slash"},
		{in: "", bad: true},
		{in: "custom:", bad: true},
		{in: "model with space", bad: true},
		{in: "model;rm -rf", bad: true},
	}
	for _, c := range cases {
		ref, err := ParseModelRef(c.in)
		if c.bad {
			if !errors.Is(err, ErrInvalidRouterConfig) {
				t.Errorf("%q: expected ErrInvalidRouterConfig, got %v", c.in, err)
			}
			continue
		}
		if err != nil || ref.Provider != c.provider || ref.Model != c.model {
			t.Errorf("%q: got %+v %v, want provider=%q model=%q", c.in, ref, err, c.provider, c.model)
		}
	}
}

var (
	testCatalogModels = []CatalogModel{
		{Provider: "anthropic", ID: "claude-sonnet-5-5", ProfileID: "p-desk"},
		{Provider: "openrouter", ID: "anthropic/claude-sonnet-4.6", ProfileID: "p-desk"},
		{Provider: "antigravity-subscription-directsdk", ID: "gemini-4-neon", ProfileID: "p-agy"},
	}
	testCatalogProviders = []CatalogProvider{
		{Slug: "anthropic", Label: "Anthropic", Configured: true, ProfileID: "p-desk"},
		{Slug: "openrouter", Label: "OpenRouter", Configured: true, ProfileID: "p-desk"},
		{Slug: "antigravity-subscription-directsdk", Label: "Antigravity", Configured: true, ProfileID: "p-agy"},
		{Slug: "openai", Label: "OpenAI", Configured: false, ProfileID: "p-desk"},
	}
)

func TestResolveModelRefUsesCatalogAsSuggestionOnly(t *testing.T) {
	// A bare id picks up the provider that advertises it, and that provider's profile.
	r, err := ResolveModelRef("claude-sonnet-5-5", "", testCatalogModels, testCatalogProviders)
	if err != nil || r.Provider != "anthropic" || r.Model != "claude-sonnet-5-5" || !r.Known || r.ProfileID != "p-desk" || !r.Configured {
		t.Fatalf("bare id: %+v %v", r, err)
	}
	// "provider/model" with a catalog provider splits into provider and model.
	r, _ = ResolveModelRef("anthropic/claude-sonnet-5-5", "", testCatalogModels, testCatalogProviders)
	if r.Provider != "anthropic" || r.Model != "claude-sonnet-5-5" || !r.Known {
		t.Fatalf("provider/model: %+v", r)
	}
	// An aggregator id whose prefix is not a provider stays a whole model id.
	r, _ = ResolveModelRef("anthropic/claude-sonnet-4.6", "openrouter", testCatalogModels, testCatalogProviders)
	if r.Provider != "openrouter" || r.Model != "anthropic/claude-sonnet-4.6" || !r.Known {
		t.Fatalf("explicit provider keeps aggregator id: %+v", r)
	}
	// A brand-new model on a known provider is NOT rejected: it is flagged and kept as typed.
	r, err = ResolveModelRef("anthropic/claude-sonnet-9-9", "", testCatalogModels, testCatalogProviders)
	if err != nil || r.Provider != "anthropic" || r.Model != "claude-sonnet-9-9" || r.Known || r.Message == "" {
		t.Fatalf("unlisted model must be accepted with a hint: %+v %v", r, err)
	}
	// An unknown provider is kept as typed (the catalog is not a whitelist) with a hint.
	r, err = ResolveModelRef("newlab/model-x", "", testCatalogModels, testCatalogProviders)
	if err != nil || r.Model != "newlab/model-x" || r.ProviderKnown || r.Message != "" && r.Provider != "" {
		t.Fatalf("unknown provider prefix stays whole id: %+v %v", r, err)
	}
	r, err = ResolveModelRef("model-x", "newlab", testCatalogModels, testCatalogProviders)
	if err != nil || r.Provider != "newlab" || r.ProviderKnown || r.Message == "" {
		t.Fatalf("explicit unknown provider must be flagged, not rejected: %+v %v", r, err)
	}
	// A provider that is listed but not logged in says so clearly.
	r, _ = ResolveModelRef("openai/gpt-9", "", testCatalogModels, testCatalogProviders)
	if r.Configured || !r.ProviderKnown || r.Message == "" {
		t.Fatalf("unconfigured provider must be reported: %+v", r)
	}
	// Syntax errors are the only hard failure.
	if _, err := ResolveModelRef("bad id", "", testCatalogModels, testCatalogProviders); !errors.Is(err, ErrInvalidRouterConfig) {
		t.Fatalf("bad id: %v", err)
	}
	if _, err := ResolveModelRef("ok-model", "bad provider!", nil, nil); !errors.Is(err, ErrInvalidRouterConfig) {
		t.Fatalf("bad provider: %v", err)
	}
}

func TestClassifyErrorKind(t *testing.T) {
	cases := []struct {
		err      error
		timedOut bool
		want     string
	}{
		{errors.New("hermes advise failed: hermesx: hermes agent unavailable"), false, ErrKindNetwork},
		{&AIRuntimeError{Status: 429, Message: "slow down"}, false, ErrKindQuota},
		{errors.New("Antigravity usage limit reached, resets in 5 hours"), false, ErrKindQuota},
		{&AIRuntimeError{Status: 401, Message: "Hermes Agent rejected the API key"}, false, ErrKindConfig},
		{&AIRuntimeError{Status: 404, Message: "Hermes endpoint or profile is unavailable"}, false, ErrKindConfig},
		{errors.New("provider \"anthropic\" not found"), false, ErrKindConfig},
		{&AIRuntimeError{Status: 502, Message: "Hermes upstream is unavailable"}, false, ErrKindNetwork},
		{errors.New("context deadline exceeded"), true, ErrKindTimeout},
		{errors.New("model claude-x does not exist"), false, ErrKindUnavailable},
		{errors.New("something odd"), false, ErrKindError},
	}
	for _, c := range cases {
		if got := ClassifyErrorKind(c.err, c.timedOut); got != c.want {
			t.Errorf("%v: got %s want %s", c.err, got, c.want)
		}
	}
}
