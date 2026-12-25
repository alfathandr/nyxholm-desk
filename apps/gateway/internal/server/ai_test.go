package server

import (
	"bufio"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func fakeOpenAI(t *testing.T, key string, fail *bool) *httptest.Server {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if *fail {
			w.WriteHeader(429)
			fmt.Fprint(w, "slow down")
			return
		}
		if r.Header.Get("Authorization") != "Bearer "+key {
			w.WriteHeader(401)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"Hi \"}}]}\n\ndata: {\"choices\":[{\"delta\":{\"content\":\"there\"}}]}\n\ndata: [DONE]\n\n")
	}))
	t.Cleanup(srv.Close)
	return srv
}

func TestAIThroughTheGateway(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	failA, failB := true, false
	a := fakeOpenAI(t, "key-a-123", &failA)
	b := fakeOpenAI(t, "key-b-123", &failB)

	if r := h.do("GET", "/v1/ai/providers", nil, nil); r.status != 401 {
		t.Fatalf("session required: %d", r.status)
	}
	mk := func(label, url, key string) string {
		hdr := bearer(access)
		hdr["X-StepUp"] = h.stepUp(va, access)
		r := h.do("POST", "/v1/ai/providers", map[string]any{"label": label, "kind": "openai", "baseUrl": url, "model": "m1", "key": key, "allowPrivate": true}, hdr)
		if r.status != 200 {
			t.Fatalf("create %s: %d %s", label, r.status, r.body)
		}
		return r.json(t)["id"].(string)
	}
	if r := h.do("POST", "/v1/ai/providers", map[string]any{"label": "x", "kind": "openai", "baseUrl": a.URL, "model": "m", "key": "abcd"}, bearer(access)); r.status != 403 && r.status != 400 {
		t.Fatalf("storing a key needs step-up: %d", r.status)
	}
	ida := mk("first", a.URL, "key-a-123")
	idb := mk("second", b.URL, "key-b-123")
	list := string(h.do("GET", "/v1/ai/providers", nil, bearer(access)).body)
	if strings.Contains(list, "key-a-123") || !strings.Contains(list, "first") {
		t.Fatalf("listing: %s", list)
	}
	if tr := h.do("POST", "/v1/ai/providers/"+idb+"/test", nil, bearer(access)).json(t); tr["ok"] != true {
		t.Fatalf("test: %v", tr)
	}
	if tr := h.do("POST", "/v1/ai/providers/"+ida+"/test", nil, bearer(access)).json(t); tr["ok"] != false || !strings.HasPrefix(tr["error"].(string), "429") {
		t.Fatalf("failing test shows the real error: %v", tr)
	}

	stream := func(auth bool) (int, string) {
		req, _ := http.NewRequest("POST", h.srv.URL+"/v1/ai/stream", strings.NewReader(`{"feature":"summarize","messages":[{"role":"user","content":"hello"}]}`))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Origin", appOr)
		if auth {
			req.Header.Set("Authorization", "Bearer "+access)
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = resp.Body.Close() }()
		var sb strings.Builder
		sc := bufio.NewScanner(resp.Body)
		for sc.Scan() {
			sb.WriteString(sc.Text() + "\n")
		}
		return resp.StatusCode, sb.String()
	}
	if code, _ := stream(false); code != 401 {
		t.Fatalf("stream needs a session: %d", code)
	}
	code, out := stream(true)
	if code != 200 || !strings.Contains(out, "event: meta") || !strings.Contains(out, `"label":"second"`) || !strings.Contains(out, `"error":"429`) || !strings.Contains(out, "event: done") || !strings.Contains(out, "Hi ") || !strings.Contains(out, "there") {
		t.Fatalf("fallback stream: %d\n%s", code, out)
	}
	// Reorder, then everything down: a clear error event, not a hang.
	hdr := bearer(access)
	if r := h.do("PUT", "/v1/ai/providers/order", map[string]any{"ids": []string{idb, ida}}, hdr); r.status != 204 {
		t.Fatalf("reorder: %d", r.status)
	}
	failA, failB = true, true
	if _, out = stream(true); !strings.Contains(out, "event: error") || !strings.Contains(out, "All providers failed") {
		t.Fatalf("all down: %s", out)
	}
	if r := h.do("POST", "/v1/ai/stream", map[string]any{"messages": []any{}}, bearer(access)); r.status != 400 {
		t.Fatalf("empty messages: %d", r.status)
	}
	usage := h.do("GET", "/v1/ai/usage?limit=10", nil, bearer(access)).json(t)["items"].([]any)
	if len(usage) < 3 {
		t.Fatalf("usage log: %v", usage)
	}
	if r := h.do("DELETE", "/v1/ai/providers/"+ida, nil, bearer(access)); r.status != 204 {
		t.Fatalf("delete: %d", r.status)
	}
	_ = httptest.NewRecorder
}
