package aix

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

func TestRedactMasksSecretsButKeepsContext(t *testing.T) {
	in := "deploy failed\nAuthorization: Bearer abcdefghijklmnop12345\nDB_PASSWORD=hunter2hunter2\napi_key: \"sk-live-abcdefghijklmnopqrst\"\n" +
		"aws AKIAABCDEFGHIJKLMNOP token ghp_abcdefghijklmnopqrstuvwx\npostgres://user:s3cret@db.internal/app\n" +
		"jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdEFGH1234\n-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----\nexit code 1"
	out := Redact(in)
	for _, leak := range []string{"abcdefghijklmnop12345", "hunter2hunter2", "sk-live-abcdefghijklmnopqrst", "AKIAABCDEFGHIJKLMNOP", "ghp_abcdefghijklmnopqrstuvwx", "s3cret", "eyJhbGciOiJIUzI1NiJ9", "MIIEow"} {
		if strings.Contains(out, leak) {
			t.Errorf("leaked %q in %q", leak, out)
		}
	}
	for _, keep := range []string{"deploy failed", "DB_PASSWORD=", "exit code 1", "db.internal/app"} {
		if !strings.Contains(out, keep) {
			t.Errorf("lost context %q in %q", keep, out)
		}
	}
	if Redact("just a normal sentence about passwords") != "just a normal sentence about passwords" {
		t.Error("plain text must be untouched")
	}
}

func newSvc(t *testing.T) *Service {
	t.Helper()
	st, err := store.Open(context.Background(), t.TempDir()+"/a.db")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	env, _ := crypto.NewEnvelope(make([]byte, 32))
	c := egress.NewPolicy("*").AllowPrivateForTests().Client(10 * time.Second)
	s := New(st.DB, env, c, c)
	s.FirstToken = 2 * time.Second
	return s
}

func sse(w http.ResponseWriter, lines ...string) {
	w.Header().Set("Content-Type", "text/event-stream")
	for _, l := range lines {
		fmt.Fprint(w, l+"\n\n")
		w.(http.Flusher).Flush()
	}
}

func openaiServer(t *testing.T, key string, bodies *[]string) *httptest.Server {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+key {
			w.WriteHeader(401)
			fmt.Fprint(w, `{"error":{"message":"bad key `+key+`"}}`)
			return
		}
		b := make([]byte, 4096)
		n, _ := r.Body.Read(b)
		if bodies != nil {
			*bodies = append(*bodies, string(b[:n]))
		}
		sse(w, `data: {"choices":[{"delta":{"content":"Hel"}}]}`, `data: {"choices":[{"delta":{"content":"lo"}}]}`, `data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":2}}`, `data: [DONE]`)
	}))
	t.Cleanup(srv.Close)
	return srv
}

type buf struct{ strings.Builder }

func (b *buf) Delta(t string) { b.WriteString(t) }

func TestThreeProtocolsStream(t *testing.T) {
	ctx := context.Background()
	s := newSvc(t)
	oa := openaiServer(t, "k-openai", nil)
	an := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("x-api-key") != "k-anthropic" || r.Header.Get("anthropic-version") == "" || r.URL.Path != "/v1/messages" {
			w.WriteHeader(401)
			return
		}
		sse(w, `event: message_start
data: {"type":"message_start","message":{"usage":{"input_tokens":11}}}`, `event: content_block_delta
data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"An"}}`, `event: content_block_delta
data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"thropic"}}`, `event: message_delta
data: {"type":"message_delta","usage":{"output_tokens":5}}`)
	}))
	t.Cleanup(an.Close)
	ge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("x-goog-api-key") != "k-gemini" || !strings.HasPrefix(r.URL.Path, "/v1beta/models/gem-1:streamGenerateContent") || r.URL.Query().Get("alt") != "sse" {
			w.WriteHeader(403)
			return
		}
		sse(w, `data: {"candidates":[{"content":{"parts":[{"text":"Gem"}]}}]}`, `data: {"candidates":[{"content":{"parts":[{"text":"ini"}]}}],"usageMetadata":{"promptTokenCount":3,"candidatesTokenCount":4}}`)
	}))
	t.Cleanup(ge.Close)

	for _, c := range []struct {
		sp   Spec
		want string
	}{
		{Spec{Label: "9r", Kind: KindOpenAI, BaseURL: oa.URL, Model: "m", Key: "k-openai", AllowPrivate: true}, "Hello"},
		{Spec{Label: "claude", Kind: KindAnthropic, BaseURL: an.URL, Model: "m", Key: "k-anthropic", AllowPrivate: true}, "Anthropic"},
		{Spec{Label: "gem", Kind: KindGemini, BaseURL: ge.URL, Model: "gem-1", Key: "k-gemini", AllowPrivate: true}, "Gemini"},
	} {
		id, err := s.Save(ctx, c.sp)
		if err != nil {
			t.Fatal(c.sp.Label, err)
		}
		tr, err := s.Test(ctx, id)
		if err != nil || !tr.OK || tr.Model != c.sp.Model {
			t.Fatalf("%s test: %+v %v", c.sp.Label, tr, err)
		}
		_ = c.want
	}
	// A wrong key surfaces the real upstream error, without echoing the key.
	id, _ := s.Save(ctx, Spec{Label: "bad", Kind: KindOpenAI, BaseURL: oa.URL, Model: "m", Key: "wrong-key-9", AllowPrivate: true})
	tr, _ := s.Test(ctx, id)
	if tr.OK || !strings.HasPrefix(tr.Error, "401") {
		t.Fatalf("bad key: %+v", tr)
	}
	if strings.Contains(tr.Error, "wrong-key-9") {
		t.Fatal("the key must be scrubbed from error text")
	}
	if _, err := s.Test(ctx, "nope"); err != ErrNotFound {
		t.Fatalf("%v", err)
	}
	u, _ := s.Usage(ctx, 50)
	if len(u) != 4 || u[0].OK {
		t.Fatalf("usage log: %+v", u)
	}
}

func TestFallbackOrderAndNoSwitchMidStream(t *testing.T) {
	ctx := context.Background()
	s := newSvc(t)
	var hits [3]atomic.Int32
	down := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits[0].Add(1)
		w.WriteHeader(429)
		fmt.Fprint(w, "quota exceeded")
	}))
	boom := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { hits[1].Add(1); w.WriteHeader(503) }))
	var bodies []string
	good := openaiServer(t, "key1", &bodies)
	t.Cleanup(down.Close)
	t.Cleanup(boom.Close)
	ids := make([]string, 3)
	for i, u := range []string{down.URL, boom.URL, good.URL} {
		ids[i], _ = s.Save(ctx, Spec{Label: fmt.Sprintf("p%d", i), Kind: KindOpenAI, BaseURL: u, Model: "m", Key: "key1", AllowPrivate: true})
	}
	var out buf
	var who string
	p, res, attempts, err := s.Complete(ctx, Request{Feature: "chat", Messages: []Message{{Role: "user", Content: "my token=abc123supersecret ok"}}}, &out, func(p Provider, _ []Attempt) { who = p.Label })
	if err != nil || p.Label != "p2" || who != "p2" || out.String() != "Hello" {
		t.Fatalf("fallback: %v %v %q %q", err, p.Label, who, out.String())
	}
	if len(attempts) != 2 || !strings.HasPrefix(attempts[0].Err, "429") || !strings.HasPrefix(attempts[1].Err, "503") {
		t.Fatalf("attempts: %+v", attempts)
	}
	if res.TokensIn != 7 || res.TokensOut != 2 {
		t.Fatalf("usage numbers: %+v", res)
	}
	if len(bodies) != 1 || strings.Contains(bodies[0], "abc123supersecret") || !strings.Contains(bodies[0], "[REDACTED]") {
		t.Fatalf("prompt must be redacted before it leaves: %v", bodies)
	}
	// Reorder: put the healthy provider first; the others are never touched.
	hits[0].Store(0)
	hits[1].Store(0)
	if err := s.Reorder(ctx, []string{ids[2], ids[0], ids[1]}); err != nil {
		t.Fatal(err)
	}
	out.Reset()
	if p, _, att, err := s.Complete(ctx, Request{Messages: []Message{{Role: "user", Content: "hi"}}}, &out, func(Provider, []Attempt) {}); err != nil || p.Label != "p2" || len(att) != 0 || hits[0].Load() != 0 {
		t.Fatalf("reorder: %v %v %v", err, p.Label, att)
	}
	for _, bad := range [][]string{{ids[0]}, {ids[0], ids[0], ids[1]}, {ids[0], ids[1], "x"}} {
		if s.Reorder(ctx, bad) != ErrInvalid {
			t.Fatalf("reorder %v must fail", bad)
		}
	}
	// Everything down → ErrAllFailed with every attempt listed.
	for _, id := range []string{ids[2]} {
		_ = s.Delete(ctx, id)
	}
	_, _, att, err := s.Complete(ctx, Request{Messages: []Message{{Role: "user", Content: "hi"}}}, &out, func(Provider, []Attempt) {})
	if err != ErrAllFailed || len(att) != 2 {
		t.Fatalf("all failed: %v %v", err, att)
	}
	empty := newSvc(t)
	if _, _, _, err := empty.Complete(ctx, Request{}, &out, func(Provider, []Attempt) {}); err != ErrNoProviders {
		t.Fatalf("%v", err)
	}
	// A stall before the first token falls through to the next provider.
	slow := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		select {
		case <-r.Context().Done():
		case <-time.After(5 * time.Second):
		}
	}))
	t.Cleanup(slow.Close)
	s2 := newSvc(t)
	s2.FirstToken = 300 * time.Millisecond
	_, _ = s2.Save(ctx, Spec{Label: "slow", Kind: KindOpenAI, BaseURL: slow.URL, Model: "m", Key: "key1", AllowPrivate: true})
	_, _ = s2.Save(ctx, Spec{Label: "fast", Kind: KindOpenAI, BaseURL: good.URL, Model: "m", Key: "key1", AllowPrivate: true})
	out.Reset()
	if p, _, att, err := s2.Complete(ctx, Request{Messages: []Message{{Role: "user", Content: "hi"}}}, &out, func(Provider, []Attempt) {}); err != nil || p.Label != "fast" || len(att) != 1 {
		t.Fatalf("stall: %v %v %v", err, p.Label, att)
	}
}

func TestMidStreamFailureDoesNotSwitchProviders(t *testing.T) {
	ctx := context.Background()
	s := newSvc(t)
	var second atomic.Int32
	half := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		sse(w, `data: {"choices":[{"delta":{"content":"par"}}]}`, `data: {"error":{"message":"overloaded"}}`)
	}))
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { second.Add(1) }))
	t.Cleanup(half.Close)
	t.Cleanup(other.Close)
	_, _ = s.Save(ctx, Spec{Label: "a", Kind: KindOpenAI, BaseURL: half.URL, Model: "m", Key: "key1", AllowPrivate: true})
	_, _ = s.Save(ctx, Spec{Label: "b", Kind: KindOpenAI, BaseURL: other.URL, Model: "m", Key: "key1", AllowPrivate: true})
	var out buf
	_, _, _, err := s.Complete(ctx, Request{Messages: []Message{{Role: "user", Content: "hi"}}}, &out, func(Provider, []Attempt) {})
	if err == nil || out.String() != "par" || second.Load() != 0 {
		t.Fatalf("a half-delivered answer must not be restarted elsewhere: %v %q %d", err, out.String(), second.Load())
	}
}

func TestValidationKeysAndPrivateGuard(t *testing.T) {
	ctx := context.Background()
	s := newSvc(t)
	bad := []Spec{
		{Label: "", Kind: KindGemini, Model: "m", Key: "abcd"},
		{Label: "x", Kind: "nope", Model: "m", Key: "abcd"},
		{Label: "x", Kind: KindOpenAI, Model: "m", Key: "abcd"},                                // openai needs a base url
		{Label: "x", Kind: KindOpenAI, BaseURL: "http://10.0.0.5/v1", Model: "m", Key: "abcd"}, // plain http needs allowPrivate
		{Label: "x", Kind: KindOpenAI, BaseURL: "https://user:pw@h/v1", Model: "m", Key: "abcd"},
		{Label: "x", Kind: KindOpenAI, BaseURL: "ftp://h/v1", Model: "m", Key: "abcd"},
		{Label: "x", Kind: KindGemini, Model: "m", Key: "ab"},
	}
	for i, sp := range bad {
		if _, err := s.Save(ctx, sp); err != ErrInvalid {
			t.Errorf("spec %d must be rejected: %v", i, err)
		}
	}
	id, err := s.Save(ctx, Spec{Label: "ok", Kind: KindGemini, Model: "m", Key: "super-secret-key"})
	if err != nil {
		t.Fatal(err)
	}
	var enc []byte
	_ = s.DB.QueryRow(`SELECT enc_key FROM ai_providers WHERE id=?`, id).Scan(&enc)
	if strings.Contains(string(enc), "super-secret-key") {
		t.Fatal("key must be sealed at rest")
	}
	// Updating without a key keeps the stored one; the listing never carries it.
	if _, err := s.Save(ctx, Spec{ID: id, Label: "renamed", Kind: KindGemini, Model: "m2"}); err != nil {
		t.Fatal(err)
	}
	ps, _ := s.load(ctx, id, true)
	if ps[0].Key != "super-secret-key" || ps[0].Label != "renamed" || ps[0].Model != "m2" {
		t.Fatalf("%+v", ps[0])
	}
	list, _ := s.List(ctx)
	if list[0].Key != "" {
		t.Fatal("list must not include keys")
	}
	if _, err := s.Save(ctx, Spec{ID: "missing", Label: "x", Kind: KindGemini, Model: "m"}); err != ErrNotFound {
		t.Fatalf("%v", err)
	}
	if err := s.Delete(ctx, id); err != nil || s.Delete(ctx, id) != ErrNotFound {
		t.Fatal("delete once")
	}
	if DefaultBase(KindGemini) == "" || DefaultBase(KindAnthropic) == "" || DefaultBase(KindOpenAI) != "" {
		t.Fatal("default bases")
	}
}

func TestMultimodalBuildAndParse(t *testing.T) {
	imgURL := "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
	mime, b64, ok := ParseImageDataURL(imgURL, "")
	if !ok || mime != "image/png" || b64 == "" {
		t.Fatalf("ParseImageDataURL failed: ok=%v mime=%q", ok, mime)
	}
	if _, _, bad := ParseImageDataURL("data:application/pdf;base64,AAAA", ""); bad {
		t.Fatal("must reject non-image data URL")
	}

	reqMsg := Request{
		Feature: "chat",
		System:  "Be helpful",
		Messages: []Message{{
			Role:    "user",
			Content: "What is in this screenshot?",
			Images:  []ImagePart{{Mime: "image/png", DataURL: imgURL}},
		}},
	}

	for _, tc := range []struct {
		kind string
		want string
	}{
		{KindOpenAI, `"type":"image_url"`},
		{KindAnthropic, `"type":"image"`},
		{KindGemini, `"inlineData"`},
	} {
		p := Provider{Kind: tc.kind, BaseURL: "https://example.test", Model: "m1", Key: "k1"}
		httpReq, err := p.build(context.Background(), reqMsg)
		if err != nil {
			t.Fatalf("%s build: %v", tc.kind, err)
		}
		raw, _ := io.ReadAll(httpReq.Body)
		if !strings.Contains(string(raw), tc.want) {
			t.Fatalf("%s payload missing %s: %s", tc.kind, tc.want, string(raw))
		}
	}
}
