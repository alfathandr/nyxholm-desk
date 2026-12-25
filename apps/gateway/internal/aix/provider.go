package aix

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// Kinds.
const (
	KindGemini    = "gemini"
	KindAnthropic = "anthropic"
	KindOpenAI    = "openai" // OpenAI-compatible, e.g. 9router
)

// DefaultBase returns the vendor endpoint used when the base URL is left empty.
func DefaultBase(kind string) string {
	switch kind {
	case KindGemini:
		return "https://generativelanguage.googleapis.com"
	case KindAnthropic:
		return "https://api.anthropic.com"
	}
	return ""
}

// ImagePart is an inline base64 image attached to a chat message.
type ImagePart struct {
	Mime    string `json:"mime"`
	DataURL string `json:"dataUrl"`
}

// Message is one chat turn.
type Message struct {
	Role    string      `json:"role"` // user | assistant
	Content string      `json:"content"`
	Images  []ImagePart `json:"images,omitempty"`
}

// Request is what a feature asks for.
type Request struct {
	Feature    string
	System     string
	Messages   []Message
	MaxTokens  int
	ProviderID string
}

// Provider is a configured backend.
type Provider struct {
	ID           string `json:"id"`
	Label        string `json:"label"`
	Kind         string `json:"kind"`
	BaseURL      string `json:"baseUrl"`
	Model        string `json:"model"`
	AllowPrivate bool   `json:"allowPrivate"`
	Key          string `json:"-"`
}

// Error carries the upstream status and a trimmed, key-free message.
type Error struct {
	Status  int
	Message string
	// Fallback reports whether the next provider should be tried (timeout, 429, 5xx, quota, auth).
	Fallback bool
}

func (e *Error) Error() string { return e.Message }

// Sink receives the streamed answer.
type Sink interface {
	Delta(text string)
}

// Result summarises one completed call.
type Result struct {
	TokensIn, TokensOut int
	Latency             time.Duration
}

// Stream calls the provider and forwards text deltas to sink. Errors before the first delta are fallback-eligible.
func (p Provider) Stream(ctx context.Context, hc *http.Client, r Request, sink Sink) (Result, error) {
	start := time.Now()
	req, err := p.build(ctx, r)
	if err != nil {
		return Result{}, &Error{Message: "invalid provider configuration", Fallback: true}
	}
	resp, err := hc.Do(req)
	if err != nil {
		return Result{}, &Error{Message: p.scrub(netMessage(err)), Fallback: true}
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode/100 != 2 {
		b, _ := io.ReadAll(io.LimitReader(resp.Body, 600))
		return Result{}, &Error{Status: resp.StatusCode, Message: p.scrub(fmt.Sprintf("%d %s", resp.StatusCode, strings.TrimSpace(string(b)))), Fallback: true}
	}
	res := Result{TokensIn: approxTokens(r)}
	var out strings.Builder
	emit := func(t string) {
		if t == "" {
			return
		}
		out.WriteString(t)
		sink.Delta(t)
	}
	sc := bufio.NewScanner(resp.Body)
	sc.Buffer(make([]byte, 64<<10), 1<<20)
	var event string
	for sc.Scan() {
		line := sc.Text()
		switch {
		case strings.HasPrefix(line, "event:"):
			event = strings.TrimSpace(line[6:])
		case strings.HasPrefix(line, "data:"):
			data := strings.TrimSpace(line[5:])
			if data == "" || data == "[DONE]" {
				continue
			}
			text, usageIn, usageOut, perr := p.parse(event, []byte(data))
			if perr != nil {
				if out.Len() == 0 {
					return Result{}, &Error{Message: p.scrub(perr.Error()), Fallback: true}
				}
				return Result{}, &Error{Message: p.scrub(perr.Error())}
			}
			emit(text)
			if usageIn > 0 {
				res.TokensIn = usageIn
			}
			if usageOut > 0 {
				res.TokensOut = usageOut
			}
		}
	}
	if err := sc.Err(); err != nil && out.Len() == 0 {
		return Result{}, &Error{Message: p.scrub(netMessage(err)), Fallback: true}
	}
	if out.Len() == 0 {
		return Result{}, &Error{Message: "empty answer", Fallback: true}
	}
	if res.TokensOut == 0 {
		res.TokensOut = (out.Len() + 3) / 4
	}
	res.Latency = time.Since(start)
	return res, nil
}

func approxTokens(r Request) int {
	n := len(r.System)
	for _, m := range r.Messages {
		n += len(m.Content) + len(m.Images)*1024
	}
	return (n + 3) / 4
}

func netMessage(err error) string {
	switch {
	case errors.Is(err, context.DeadlineExceeded):
		return "timeout"
	case errors.Is(err, context.Canceled):
		return "canceled"
	}
	var ue *url.Error
	if errors.As(err, &ue) {
		return "request failed: " + ue.Err.Error()
	}
	return "request failed"
}

// scrub removes the API key if an upstream echoed it.
func (p Provider) scrub(s string) string {
	if p.Key != "" {
		s = strings.ReplaceAll(s, p.Key, mask)
	}
	if len(s) > 400 {
		s = s[:400]
	}
	return s
}

func (p Provider) endpoint() string {
	base := strings.TrimRight(p.BaseURL, "/")
	if base == "" {
		base = DefaultBase(p.Kind)
	}
	return base
}

// ParseImageDataURL validates a data:image/(png|jpeg|webp|gif);base64,... string and extracts its MIME type and raw base64 payload.
func ParseImageDataURL(dataURL, fallbackMime string) (mime, b64 string, ok bool) {
	if !strings.HasPrefix(dataURL, "data:") {
		return "", "", false
	}
	rest := strings.TrimPrefix(dataURL, "data:")
	meta, payload, found := strings.Cut(rest, ",")
	if !found || payload == "" {
		return "", "", false
	}
	if !strings.HasSuffix(strings.ToLower(meta), ";base64") {
		return "", "", false
	}
	m := strings.ToLower(strings.TrimSuffix(meta, ";base64"))
	if m == "" {
		m = strings.ToLower(strings.TrimSpace(fallbackMime))
	}
	switch m {
	case "image/png", "image/jpeg", "image/webp", "image/gif":
		return m, payload, true
	case "image/jpg":
		return "image/jpeg", payload, true
	default:
		return "", "", false
	}
}

func (p Provider) build(ctx context.Context, r Request) (*http.Request, error) {
	max := r.MaxTokens
	if max <= 0 || max > 8192 {
		max = 2048
	}
	var (
		target string
		body   any
		hdr    = http.Header{"Content-Type": {"application/json"}, "Accept": {"text/event-stream"}}
	)
	switch p.Kind {
	case KindOpenAI:
		target = p.endpoint() + "/chat/completions"
		msgs := make([]map[string]any, 0, len(r.Messages)+1)
		if r.System != "" {
			msgs = append(msgs, map[string]any{"role": "system", "content": r.System})
		}
		for _, m := range r.Messages {
			if len(m.Images) == 0 {
				msgs = append(msgs, map[string]any{"role": m.Role, "content": m.Content})
				continue
			}
			parts := make([]map[string]any, 0, len(m.Images)+1)
			if m.Content != "" {
				parts = append(parts, map[string]any{"type": "text", "text": m.Content})
			}
			for _, img := range m.Images {
				if mime, b64, ok := ParseImageDataURL(img.DataURL, img.Mime); ok {
					parts = append(parts, map[string]any{
						"type":      "image_url",
						"image_url": map[string]string{"url": "data:" + mime + ";base64," + b64},
					})
				}
			}
			msgs = append(msgs, map[string]any{"role": m.Role, "content": parts})
		}
		body = map[string]any{"model": p.Model, "messages": msgs, "stream": true, "max_tokens": max}
		hdr.Set("Authorization", "Bearer "+p.Key)
	case KindAnthropic:
		target = p.endpoint() + "/v1/messages"
		msgs := make([]map[string]any, 0, len(r.Messages))
		for _, m := range r.Messages {
			if len(m.Images) == 0 {
				msgs = append(msgs, map[string]any{"role": m.Role, "content": m.Content})
				continue
			}
			parts := make([]map[string]any, 0, len(m.Images)+1)
			for _, img := range m.Images {
				if mime, b64, ok := ParseImageDataURL(img.DataURL, img.Mime); ok {
					parts = append(parts, map[string]any{
						"type": "image",
						"source": map[string]string{
							"type":       "base64",
							"media_type": mime,
							"data":       b64,
						},
					})
				}
			}
			if m.Content != "" {
				parts = append(parts, map[string]any{"type": "text", "text": m.Content})
			}
			msgs = append(msgs, map[string]any{"role": m.Role, "content": parts})
		}
		b := map[string]any{"model": p.Model, "messages": msgs, "stream": true, "max_tokens": max}
		if r.System != "" {
			b["system"] = r.System
		}
		body = b
		hdr.Set("x-api-key", p.Key)
		hdr.Set("anthropic-version", "2023-06-01")
	case KindGemini:
		target = p.endpoint() + "/v1beta/models/" + url.PathEscape(p.Model) + ":streamGenerateContent?alt=sse"
		contents := make([]map[string]any, 0, len(r.Messages))
		for _, m := range r.Messages {
			role := "user"
			if m.Role == "assistant" {
				role = "model"
			}
			parts := make([]map[string]any, 0, len(m.Images)+1)
			if m.Content != "" {
				parts = append(parts, map[string]any{"text": m.Content})
			}
			for _, img := range m.Images {
				if mime, b64, ok := ParseImageDataURL(img.DataURL, img.Mime); ok {
					parts = append(parts, map[string]any{
						"inlineData": map[string]string{
							"mimeType": mime,
							"data":     b64,
						},
					})
				}
			}
			contents = append(contents, map[string]any{"role": role, "parts": parts})
		}
		b := map[string]any{"contents": contents, "generationConfig": map[string]any{"maxOutputTokens": max}}
		if r.System != "" {
			b["systemInstruction"] = map[string]any{"parts": []map[string]string{{"text": r.System}}}
		}
		body = b
		hdr.Set("x-goog-api-key", p.Key)
	default:
		return nil, errors.New("unknown kind")
	}
	buf, err := json.Marshal(body)
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, target, bytes.NewReader(buf))
	if err != nil {
		return nil, err
	}
	req.Header = hdr
	return req, nil
}

// parse extracts the text delta (and usage when present) from one SSE data payload.
func (p Provider) parse(event string, data []byte) (text string, in, out int, err error) {
	switch p.Kind {
	case KindOpenAI:
		var v struct {
			Choices []struct {
				Delta struct {
					Content string `json:"content"`
				} `json:"delta"`
			} `json:"choices"`
			Usage *struct {
				P int `json:"prompt_tokens"`
				C int `json:"completion_tokens"`
			} `json:"usage"`
			Error *struct {
				Message string `json:"message"`
			} `json:"error"`
		}
		if json.Unmarshal(data, &v) != nil {
			return "", 0, 0, nil
		}
		if v.Error != nil {
			return "", 0, 0, errors.New(v.Error.Message)
		}
		if len(v.Choices) > 0 {
			text = v.Choices[0].Delta.Content
		}
		if v.Usage != nil {
			in, out = v.Usage.P, v.Usage.C
		}
	case KindAnthropic:
		var v struct {
			Type  string `json:"type"`
			Delta struct {
				Text string `json:"text"`
			} `json:"delta"`
			Usage *struct {
				In  int `json:"input_tokens"`
				Out int `json:"output_tokens"`
			} `json:"usage"`
			Message *struct {
				Usage *struct {
					In int `json:"input_tokens"`
				} `json:"usage"`
			} `json:"message"`
			Error *struct {
				Message string `json:"message"`
			} `json:"error"`
		}
		if json.Unmarshal(data, &v) != nil {
			return "", 0, 0, nil
		}
		if v.Type == "error" || v.Error != nil {
			msg := "provider error"
			if v.Error != nil {
				msg = v.Error.Message
			}
			return "", 0, 0, errors.New(msg)
		}
		if v.Type == "content_block_delta" {
			text = v.Delta.Text
		}
		if v.Usage != nil {
			out = v.Usage.Out
		}
		if v.Message != nil && v.Message.Usage != nil {
			in = v.Message.Usage.In
		}
	case KindGemini:
		var v struct {
			Candidates []struct {
				Content struct {
					Parts []struct {
						Text string `json:"text"`
					} `json:"parts"`
				} `json:"content"`
			} `json:"candidates"`
			Usage *struct {
				P int `json:"promptTokenCount"`
				C int `json:"candidatesTokenCount"`
			} `json:"usageMetadata"`
			Error *struct {
				Message string `json:"message"`
			} `json:"error"`
		}
		if json.Unmarshal(data, &v) != nil {
			return "", 0, 0, nil
		}
		if v.Error != nil {
			return "", 0, 0, errors.New(v.Error.Message)
		}
		for _, c := range v.Candidates {
			for _, part := range c.Content.Parts {
				text += part.Text
			}
		}
		if v.Usage != nil {
			in, out = v.Usage.P, v.Usage.C
		}
	}
	_ = event
	return text, in, out, nil
}
