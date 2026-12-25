package server

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/coder/websocket"
	"golang.org/x/crypto/ssh"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx/sshtest"
)

func hopBody(s *sshtest.Server, pw string, known ...string) map[string]any {
	h := map[string]any{"address": s.Host, "port": s.Port, "user": "alice", "password": pw}
	if len(known) > 0 {
		h["knownFingerprints"] = known
	}
	return h
}

func TestSSHEndToEndThroughTheGateway(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	srv := sshtest.StartT(t, "pw")
	srv.Home = t.TempDir()

	// Unauthenticated callers get nothing.
	for _, p := range []string{"/v1/ssh/sessions", "/v1/ssh/logs"} {
		if r := h.do("GET", p, nil, nil); r.status != 401 {
			t.Fatalf("%s without session: %d", p, r.status)
		}
	}
	if r := h.do("POST", "/v1/ssh/tickets", nil, nil); r.status != 401 {
		t.Fatalf("tickets without session: %d", r.status)
	}

	// Connection test: unknown key is reported, never trusted.
	r := h.do("POST", "/v1/ssh/test", map[string]any{"hops": []any{hopBody(srv, "pw")}}, bearer(access))
	if r.status != 200 {
		t.Fatalf("test: %d %s", r.status, r.body)
	}
	if j := r.json(t); j["hostKey"] != "unknown" || j["auth"] != "skipped" || j["fingerprint"] != srv.Fingerprint() {
		t.Fatalf("test result: %v", j)
	}
	r = h.do("POST", "/v1/ssh/test", map[string]any{"hops": []any{hopBody(srv, "pw", srv.Fingerprint())}}, bearer(access))
	if j := r.json(t); j["auth"] != "ok" || j["hostKey"] != "known" {
		t.Fatalf("test known: %v", j)
	}
	if r := h.do("POST", "/v1/ssh/test", map[string]any{"hops": []any{}}, bearer(access)); r.status != 400 {
		t.Fatalf("empty hops: %d", r.status)
	}

	// Terminal over the real WebSocket route.
	tk := h.do("POST", "/v1/ssh/tickets", nil, bearer(access)).json(t)["ticket"].(string)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	wsURL := "ws" + strings.TrimPrefix(h.srv.URL, "http") + "/v1/ws/ssh?ticket="
	c, _, err := websocket.Dial(ctx, wsURL+tk, &websocket.DialOptions{HTTPHeader: map[string][]string{"Origin": {appOr}}})
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = c.CloseNow() }()
	if _, _, err := websocket.Dial(ctx, wsURL+tk, nil); err == nil {
		t.Fatal("ticket must be single use")
	}
	msg, _ := json.Marshal(map[string]any{"t": "connect", "hostId": "host-1", "label": "dev box", "record": true, "hops": []any{hopBody(srv, "pw", srv.Fingerprint())}})
	_ = c.Write(ctx, websocket.MessageText, msg)
	var seen strings.Builder
	for !strings.Contains(seen.String(), "welcome alice") {
		_, b, err := c.Read(ctx)
		if err != nil {
			t.Fatalf("read: %v (%q)", err, seen.String())
		}
		seen.Write(b)
	}
	if got := h.do("GET", "/v1/ssh/sessions", nil, bearer(access)).json(t)["items"].([]any); len(got) != 1 || got[0].(map[string]any)["hostId"] != "host-1" {
		t.Fatalf("sessions: %v", got)
	}
	_ = c.Write(ctx, websocket.MessageBinary, []byte("exit\n"))
	for { // wait for the exit message
		typ, b, err := c.Read(ctx)
		if err != nil {
			t.Fatal(err)
		}
		if typ == websocket.MessageText && strings.Contains(string(b), `"exit"`) {
			break
		}
	}

	// History, with the recording available only after step-up.
	var logs []any
	for i := 0; i < 50 && len(logs) == 0; i++ {
		logs = h.do("GET", "/v1/ssh/logs?result=ok", nil, bearer(access)).json(t)["items"].([]any)
		time.Sleep(50 * time.Millisecond)
	}
	if len(logs) != 1 {
		t.Fatalf("logs: %v", logs)
	}
	e := logs[0].(map[string]any)
	if e["method"] != "password" || e["label"] != "dev box" || e["hasRecording"] != true || e["user"] != "alice" {
		t.Fatalf("log entry: %v", e)
	}
	if strings.Contains(string(h.do("GET", "/v1/ssh/logs", nil, bearer(access)).body), "pw") && strings.Contains(string(h.do("GET", "/v1/ssh/logs", nil, bearer(access)).body), `"password"`) {
		t.Fatal("logs must not carry credentials")
	}
	id := e["id"].(string)
	if r := h.do("GET", "/v1/ssh/recordings/"+id, nil, bearer(access)); r.status != 400 && r.status != 401 && r.status != 403 {
		t.Fatalf("recording without step-up: %d", r.status)
	}
	step := h.stepUp(va, access)
	hdr := bearer(access)
	hdr["X-StepUp"] = step
	rec := h.do("GET", "/v1/ssh/recordings/"+id, nil, hdr)
	if rec.status != 200 || !strings.Contains(string(rec.body), "welcome alice") || !strings.HasPrefix(string(rec.body), `{"version":2`) {
		t.Fatalf("recording: %d %q", rec.status, rec.body)
	}

	// Failed attempts are logged too.
	_ = h.do("POST", "/v1/ssh/test", map[string]any{"hops": []any{hopBody(srv, "bad", srv.Fingerprint())}}, bearer(access))
	tk = h.do("POST", "/v1/ssh/tickets", nil, bearer(access)).json(t)["ticket"].(string)
	c2, _, _ := websocket.Dial(ctx, wsURL+tk, &websocket.DialOptions{HTTPHeader: map[string][]string{"Origin": {appOr}}})
	msg, _ = json.Marshal(map[string]any{"t": "connect", "hops": []any{hopBody(srv, "bad", srv.Fingerprint())}})
	_ = c2.Write(ctx, websocket.MessageText, msg)
	_, b, _ := c2.Read(ctx)
	if !strings.Contains(string(b), "auth_failed") {
		t.Fatalf("expected auth_failed, got %s", b)
	}
	failed := h.do("GET", "/v1/ssh/logs?result=failed", nil, bearer(access)).json(t)["items"].([]any)
	if len(failed) != 1 || failed[0].(map[string]any)["error"] != "auth_failed" {
		t.Fatalf("failed log: %v", failed)
	}
	// Audit stream carries a minimal event, never credentials.
	au := string(h.do("GET", "/v1/audit?action=ssh.connection", nil, bearer(access)).body)
	if !strings.Contains(au, "ssh.connection") || strings.Contains(au, `"pw"`) {
		t.Fatalf("audit: %s", au)
	}

	// Install key needs step-up; duplicates are skipped; permissions are safe.
	_, pub := sshtest.NewKey("")
	body := map[string]any{"hops": []any{hopBody(srv, "pw", srv.Fingerprint())}, "publicKey": string(ssh.MarshalAuthorizedKey(pub))}
	if r := h.do("POST", "/v1/ssh/install-key", body, bearer(access)); r.status != 400 && r.status != 401 && r.status != 403 {
		t.Fatalf("install-key without step-up: %d", r.status)
	}
	for _, want := range []string{"added", "exists"} {
		r := h.do("POST", "/v1/ssh/install-key", body, hdr)
		if r.status != 200 || r.json(t)["result"] != want {
			t.Fatalf("install-key %s: %d %s", want, r.status, r.body)
		}
	}
	if st, err := os.Stat(filepath.Join(srv.Home, ".ssh", "authorized_keys")); err != nil || st.Mode().Perm() != 0o600 {
		t.Fatalf("authorized_keys: %v %v", st, err)
	}

	// Multi-host run: output is separated per host; an unknown key never runs.
	run := map[string]any{"command": "echo hi-$HOME >/dev/null; echo done", "targets": []any{
		map[string]any{"hostId": "a", "hops": []any{hopBody(srv, "pw", srv.Fingerprint())}},
		map[string]any{"hostId": "b", "hops": []any{hopBody(srv, "pw")}},
	}}
	rr := h.do("POST", "/v1/ssh/snippets/run", run, bearer(access))
	res := rr.json(t)["results"].([]any)
	if rr.status != 200 || len(res) != 2 || !strings.Contains(res[0].(map[string]any)["output"].(string), "done") || res[1].(map[string]any)["error"] != "host_key_rejected" {
		t.Fatalf("run: %d %s", rr.status, rr.body)
	}
	if r := h.do("DELETE", "/v1/ssh/sessions/nope", nil, bearer(access)); r.status != 404 {
		t.Fatalf("delete unknown: %d", r.status)
	}
}

func TestSSHKeyGenerateAndInspect(t *testing.T) {
	h := newHarness(t, true)
	_, access := h.onboard()
	if r := h.do("POST", "/v1/ssh/keys/generate", map[string]any{}, nil); r.status != 401 {
		t.Fatalf("generate without session: %d", r.status)
	}
	g := h.do("POST", "/v1/ssh/keys/generate", map[string]any{"type": "ed25519", "passphrase": "pp", "comment": "x"}, bearer(access)).json(t)
	if g["keyType"] != "ssh-ed25519" || !strings.HasPrefix(g["fingerprint"].(string), "SHA256:") || !strings.Contains(g["privateKey"].(string), "OPENSSH PRIVATE KEY") {
		t.Fatalf("generate: %v", g)
	}
	in := h.do("POST", "/v1/ssh/keys/inspect", map[string]any{"privateKey": g["privateKey"]}, bearer(access)).json(t)
	if in["needsPassphrase"] != true || in["publicKey"] != nil {
		t.Fatalf("encrypted key without passphrase: %v", in)
	}
	in = h.do("POST", "/v1/ssh/keys/inspect", map[string]any{"privateKey": g["privateKey"], "passphrase": "pp"}, bearer(access)).json(t)
	if in["fingerprint"] != g["fingerprint"] || in["publicKey"] != g["publicKey"] {
		t.Fatalf("inspect: %v", in)
	}
	if r := h.do("POST", "/v1/ssh/keys/inspect", map[string]any{"privateKey": "nope"}, bearer(access)); r.status != 400 {
		t.Fatalf("garbage key: %d", r.status)
	}
	if r := h.do("POST", "/v1/ssh/keys/generate", map[string]any{"type": "dsa"}, bearer(access)); r.status != 400 {
		t.Fatalf("unsupported type: %d", r.status)
	}
}

// The connection log is written when a session ends, which is exactly when the request context is cancelled.
func TestLogSSHSurvivesACancelledContext(t *testing.T) {
	h := newHarness(t, true)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	h.feat.LogSSH(ctx, sshx.LogEntry{ID: "log-1", Address: "10.0.0.1", User: "alice", Method: "password", StartedAt: time.Now().Add(-time.Minute), EndedAt: time.Now(), Result: "ok"})
	row, err := h.st.GetSSHLog(context.Background(), "log-1")
	if err != nil || row.Address != "10.0.0.1" {
		t.Fatalf("history entry lost after the context was cancelled: %v %+v", err, row)
	}
}
