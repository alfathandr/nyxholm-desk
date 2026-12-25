package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/aix"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

func aiErr(err error) error {
	switch {
	case errors.Is(err, aix.ErrInvalid):
		return problem.ErrBadRequest
	case errors.Is(err, aix.ErrNotFound):
		return problem.ErrNotFound
	}
	return err
}

func aiView(p aix.Provider) map[string]interface{} {
	return map[string]interface{}{"id": p.ID, "label": p.Label, "kind": p.Kind, "baseUrl": p.BaseURL, "model": p.Model, "allowPrivate": p.AllowPrivate}
}

// ListAiProviders lists providers in fallback order, never with keys (AI-07).
func (f *Features) ListAiProviders(ctx context.Context, _ api.ListAiProvidersRequestObject) (api.ListAiProvidersResponseObject, error) {
	ps, err := f.AI.List(ctx)
	if err != nil {
		return nil, err
	}
	items := make([]map[string]interface{}, 0, len(ps))
	for _, p := range ps {
		items = append(items, aiView(p))
	}
	return api.ListAiProviders200JSONResponse{Items: items}, nil
}

func specOf(id string, b api.AiProviderRequest) aix.Spec {
	return aix.Spec{ID: id, Label: b.Label, Kind: string(b.Kind), BaseURL: deref(b.BaseUrl), Model: b.Model, Key: deref(b.Key), AllowPrivate: deref(b.AllowPrivate)}
}

// CreateAiProvider stores a provider (step-up enforced by the gate).
func (f *Features) CreateAiProvider(ctx context.Context, req api.CreateAiProviderRequestObject) (api.CreateAiProviderResponseObject, error) {
	id, err := f.AI.Save(ctx, specOf("", *req.Body))
	if err != nil {
		f.record(ctx, "ai.provider.save", "failure", nil)
		return nil, aiErr(err)
	}
	f.record(ctx, "ai.provider.save", "success", map[string]string{"kind": string(req.Body.Kind)})
	return api.CreateAiProvider200JSONResponse{"id": id}, nil
}

// UpdateAiProvider changes a provider; an empty key keeps the stored one.
func (f *Features) UpdateAiProvider(ctx context.Context, req api.UpdateAiProviderRequestObject) (api.UpdateAiProviderResponseObject, error) {
	id, err := f.AI.Save(ctx, specOf(req.Id, *req.Body))
	if err != nil {
		return nil, aiErr(err)
	}
	f.record(ctx, "ai.provider.save", "success", map[string]string{"kind": string(req.Body.Kind)})
	return api.UpdateAiProvider200JSONResponse{"id": id}, nil
}

// DeleteAiProvider removes a provider.
func (f *Features) DeleteAiProvider(ctx context.Context, req api.DeleteAiProviderRequestObject) (api.DeleteAiProviderResponseObject, error) {
	if err := f.AI.Delete(ctx, req.Id); err != nil {
		return nil, aiErr(err)
	}
	f.record(ctx, "ai.provider.delete", "success", nil)
	return api.DeleteAiProvider204Response{}, nil
}

// ReorderAiProviders sets the fallback order (AI-03).
func (f *Features) ReorderAiProviders(ctx context.Context, req api.ReorderAiProvidersRequestObject) (api.ReorderAiProvidersResponseObject, error) {
	if err := f.AI.Reorder(ctx, req.Body.Ids); err != nil {
		return nil, aiErr(err)
	}
	return api.ReorderAiProviders204Response{}, nil
}

// TestAiProvider runs the connection test (AI-02).
func (f *Features) TestAiProvider(ctx context.Context, req api.TestAiProviderRequestObject) (api.TestAiProviderResponseObject, error) {
	r, err := f.AI.Test(ctx, req.Id)
	if err != nil {
		return nil, aiErr(err)
	}
	return api.TestAiProvider200JSONResponse(toMap(r)), nil
}

// ListAiUsage returns the usage log (AI-06).
func (f *Features) ListAiUsage(ctx context.Context, req api.ListAiUsageRequestObject) (api.ListAiUsageResponseObject, error) {
	limit := 50
	if req.Params.Limit != nil {
		limit = *req.Params.Limit
	}
	rows, err := f.AI.Usage(ctx, limit)
	if err != nil {
		return nil, err
	}
	return api.ListAiUsage200JSONResponse{Items: toList(rows)}, nil
}

// maxAIBody bounds a multimodal AI prompt (text + up to several base64 screenshots).
const (
	maxAIBody          = 24 << 20
	maxAIImagesPerMsg  = 6
	maxAIImageDataSize = 7 << 20 // ~5 MiB image as base64 data URL
)

// AIStream is the streaming endpoint POST /v1/ai/stream (Server-Sent Events). Session auth is applied by the caller.
// Events: meta {provider,label,model,attempts}, delta {text}, error {message}, done {tokensIn,tokensOut}.
func (f *Features) AIStream() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var in struct {
			Feature    string        `json:"feature"`
			System     string        `json:"system"`
			Messages   []aix.Message `json:"messages"`
			MaxTokens  int           `json:"maxTokens"`
			ProviderID string        `json:"providerId"`
		}
		defer func() { _ = r.Body.Close() }()
		if err := json.NewDecoder(io.LimitReader(r.Body, maxAIBody)).Decode(&in); err != nil || len(in.Messages) == 0 || len(in.Messages) > 40 {
			problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Bad Request")
			return
		}
		total := len(in.System)
		for _, m := range in.Messages {
			if (m.Role != "user" && m.Role != "assistant") || (m.Content == "" && len(m.Images) == 0) {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Bad Request")
				return
			}
			if len(m.Images) > maxAIImagesPerMsg {
				problem.Write(w, r, http.StatusRequestEntityTooLarge, problem.CodeTooLarge, "Too many images")
				return
			}
			for _, img := range m.Images {
				if len(img.DataURL) > maxAIImageDataSize {
					problem.Write(w, r, http.StatusRequestEntityTooLarge, problem.CodeTooLarge, "Image too large")
					return
				}
				if _, _, ok := aix.ParseImageDataURL(img.DataURL, img.Mime); !ok {
					problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Unsupported image attachment")
					return
				}
			}
			total += len(m.Content)
		}
		if total > 200_000 {
			problem.Write(w, r, http.StatusRequestEntityTooLarge, problem.CodeTooLarge, "Payload too large")
			return
		}
		rc := http.NewResponseController(w)                      // follows Unwrap through the middleware writers
		_ = rc.SetWriteDeadline(time.Now().Add(6 * time.Minute)) // streaming outlives the server's 60 s write timeout
		h := w.Header()
		h.Set("Content-Type", "text/event-stream")
		h.Set("Cache-Control", "no-store")
		h.Set("X-Accel-Buffering", "no")
		w.WriteHeader(http.StatusOK)
		send := func(event string, v any) {
			b, _ := json.Marshal(v)
			fmt.Fprintf(w, "event: %s\ndata: %s\n\n", event, b)
			_ = rc.Flush()
		}
		feature := strings.TrimSpace(in.Feature)
		if len(feature) > 32 || feature == "" {
			feature = "chat"
		}
		ctx, cancel := context.WithTimeout(r.Context(), 5*time.Minute)
		defer cancel()
		p, res, attempts, err := f.AI.Complete(ctx, aix.Request{Feature: feature, System: in.System, Messages: in.Messages, MaxTokens: in.MaxTokens, ProviderID: strings.TrimSpace(in.ProviderID)},
			sinkFn(func(t string) { send("delta", map[string]string{"text": t}) }),
			func(p aix.Provider, att []aix.Attempt) {
				names := make([]map[string]string, 0, len(att))
				for _, a := range att {
					names = append(names, map[string]string{"label": a.Provider.Label, "error": a.Err})
				}
				send("meta", map[string]any{"provider": p.ID, "label": p.Label, "model": p.Model, "attempts": names})
			})
		if err != nil {
			msg := "All providers failed."
			switch {
			case errors.Is(err, aix.ErrNoProviders):
				msg = "No AI provider is configured."
			case !errors.Is(err, aix.ErrAllFailed):
				msg = "The answer was interrupted."
			}
			names := make([]map[string]string, 0, len(attempts))
			for _, a := range attempts {
				names = append(names, map[string]string{"label": a.Provider.Label, "error": a.Err})
			}
			send("error", map[string]any{"message": msg, "attempts": names})
			return
		}
		f.record(ctx, "ai.use", "success", map[string]string{"feature": feature, "provider": p.Label})
		send("done", map[string]int{"tokensIn": res.TokensIn, "tokensOut": res.TokensOut})
	})
}

type sinkFn func(string)

func (f sinkFn) Delta(t string) { f(t) }
