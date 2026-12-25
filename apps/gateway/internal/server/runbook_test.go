package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestRunbookRunLifecycle(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	site := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { _, _ = w.Write([]byte("hello nyx")) }))
	t.Cleanup(site.Close)

	body := map[string]any{"name": "Restart stack", "steps": 3}
	if r := h.do("POST", "/v1/runbook/runs", body, nil); r.status != 401 && r.status != 400 {
		t.Fatalf("needs a session: %d", r.status)
	}
	if r := h.do("POST", "/v1/runbook/runs", body, bearer(access)); r.status != 403 && r.status != 400 {
		t.Fatalf("starting a run needs step-up: %d", r.status)
	}
	check := map[string]any{"url": site.URL, "keyword": "hello"}
	if r := h.do("POST", "/v1/runbook/runs/not-a-run/http-check", check, bearer(access)); r.status != 404 {
		t.Fatalf("http-check without an authorised run: %d", r.status)
	}
	hdr := bearer(access)
	hdr["X-StepUp"] = h.stepUp(va, access)
	id, _ := h.do("POST", "/v1/runbook/runs", body, hdr).json(t)["id"].(string)
	if id == "" {
		t.Fatal("run id")
	}
	res := h.do("POST", "/v1/runbook/runs/"+id+"/http-check", check, bearer(access)).json(t)
	if res["ok"] != true || res["status"].(float64) != 200 {
		t.Fatalf("check: %v", res)
	}
	miss := h.do("POST", "/v1/runbook/runs/"+id+"/http-check", map[string]any{"url": site.URL, "keyword": "absent-word"}, bearer(access)).json(t)
	if miss["ok"] != false {
		t.Fatalf("keyword must be required: %v", miss)
	}
	if r := h.do("POST", "/v1/runbook/runs/"+id+"/http-check", map[string]any{"url": "ftp://x"}, bearer(access)); r.status != 400 {
		t.Fatalf("bad url: %d", r.status)
	}
	if r := h.do("POST", "/v1/runbook/runs/"+id+"/finish", map[string]any{"outcome": "failed", "failedStep": 1}, bearer(access)); r.status != 204 {
		t.Fatalf("finish: %d", r.status)
	}
	if r := h.do("POST", "/v1/runbook/runs/"+id+"/finish", map[string]any{"outcome": "success"}, bearer(access)); r.status != 404 {
		t.Fatalf("a run finishes once: %d", r.status)
	}
	if r := h.do("POST", "/v1/runbook/runs/"+id+"/http-check", check, bearer(access)); r.status != 404 {
		t.Fatalf("a finished run cannot probe: %d", r.status)
	}
	audit := string(h.do("GET", "/v1/audit?limit=100", nil, bearer(access)).body)
	for _, want := range []string{"runbook.start", "runbook.finish"} {
		if !strings.Contains(audit, want) {
			t.Fatalf("audit must contain %s", want)
		}
	}
}
