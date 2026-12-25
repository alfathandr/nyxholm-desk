package sshx

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/coder/websocket"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx/sshtest"
)

type wsEnv struct {
	m   *Manager
	srv *httptest.Server
}

func newWS(t *testing.T) *wsEnv {
	m := newMgr()
	h := &WSHandler{Mgr: m, OriginHosts: []string{"app.example"}, SessionValid: func(_ context.Context, id string) bool { return id != "dead" }}
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	return &wsEnv{m: m, srv: srv}
}

func (e *wsEnv) dial(t *testing.T, auth string) *websocket.Conn {
	t.Helper()
	tk, _ := e.m.IssueTicket(auth)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	c, _, err := websocket.Dial(ctx, "ws"+strings.TrimPrefix(e.srv.URL, "http")+"/?ticket="+tk, &websocket.DialOptions{HTTPHeader: http.Header{"Origin": {"https://app.example"}}})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = c.CloseNow() })
	return c
}

func send(t *testing.T, c *websocket.Conn, v any) {
	t.Helper()
	b, _ := json.Marshal(v)
	if err := c.Write(context.Background(), websocket.MessageText, b); err != nil {
		t.Fatal(err)
	}
}

// next returns the next control message; binary payload is appended to *data.
func next(t *testing.T, c *websocket.Conn, data *strings.Builder) map[string]any {
	t.Helper()
	for {
		if m := step(t, c, data); m != nil {
			return m
		}
	}
}

// step reads one frame: nil for binary data, the decoded message for control frames.
func step(t *testing.T, c *websocket.Conn, data *strings.Builder) map[string]any {
	t.Helper()
	{
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		typ, b, err := c.Read(ctx)
		cancel()
		if err != nil {
			t.Fatalf("read: %v (data so far %q)", err, data.String())
		}
		if typ == websocket.MessageBinary {
			data.Write(b)
			return nil
		}
		var m map[string]any
		_ = json.Unmarshal(b, &m)
		return m
	}
}

func connectMsg(s *sshtest.Server, known ...string) map[string]any {
	return map[string]any{"t": "connect", "hostId": "h1", "cols": 100, "rows": 30, "hops": []map[string]any{
		{"address": s.Host, "port": s.Port, "user": "alice", "password": "pw", "knownFingerprints": known},
	}}
}

func waitData(t *testing.T, c *websocket.Conn, data *strings.Builder, want string) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for !strings.Contains(data.String(), want) {
		if time.Now().After(deadline) {
			t.Fatalf("waiting for %q, have %q", want, data.String())
		}
		step(t, c, data)
	}
}

func TestWSTicketOriginAndSession(t *testing.T) {
	e := newWS(t)
	// No/used/invalid tickets.
	for _, q := range []string{"", "?ticket=nope"} {
		resp, err := http.Get(e.srv.URL + "/" + q)
		if err != nil || resp.StatusCode != 401 {
			t.Fatalf("q=%q: %v %v", q, resp, err)
		}
		_ = resp.Body.Close()
	}
	// A dead auth session cannot use a valid ticket.
	tk, _ := e.m.IssueTicket("dead")
	resp, _ := http.Get(e.srv.URL + "/?ticket=" + tk)
	if resp.StatusCode != 401 {
		t.Fatalf("dead session: %d", resp.StatusCode)
	}
	_ = resp.Body.Close()
	// A foreign Origin is refused.
	tk, _ = e.m.IssueTicket("ok")
	_, _, err := websocket.Dial(context.Background(), "ws"+strings.TrimPrefix(e.srv.URL, "http")+"/?ticket="+tk,
		&websocket.DialOptions{HTTPHeader: http.Header{"Origin": {"https://evil.example"}}})
	if err == nil {
		t.Fatal("foreign origin must be rejected")
	}
}

func TestWSConnectTOFUEchoResumeAndExit(t *testing.T) {
	srv := sshtest.StartT(t, "pw")
	e := newWS(t)
	c := e.dial(t, "ok")
	var data strings.Builder
	send(t, c, connectMsg(srv))
	m := next(t, c, &data)
	if m["t"] != "hostkey.verify" || m["fingerprint"] != srv.Fingerprint() || m["known"] != false {
		t.Fatalf("verify: %v", m)
	}
	send(t, c, map[string]any{"t": "hostkey.accept", "fingerprint": srv.Fingerprint()})
	m = next(t, c, &data)
	if m["t"] != "connected" {
		t.Fatalf("connected: %v", m)
	}
	sid := m["sessionId"].(string)
	waitData(t, c, &data, "welcome alice")
	if err := c.Write(context.Background(), websocket.MessageBinary, []byte("ping1\n")); err != nil {
		t.Fatal(err)
	}
	waitData(t, c, &data, "echo:ping1")
	send(t, c, map[string]any{"t": "ping"})
	if m := next(t, c, &data); m["t"] != "pong" {
		t.Fatalf("pong: %v", m)
	}
	got := uint64(len(data.String()))

	// Browser drops; the session keeps running and is resumed on a new socket.
	_ = c.CloseNow()
	time.Sleep(200 * time.Millisecond)
	s, ok := e.m.Get(sid)
	if !ok {
		t.Fatal("session must survive the disconnect")
	}
	_ = s.Write([]byte("offline\n"))
	time.Sleep(200 * time.Millisecond)

	c2 := e.dial(t, "ok")
	var d2 strings.Builder
	send(t, c2, map[string]any{"t": "resume", "sessionId": sid, "lastSeq": got})
	if m := next(t, c2, &d2); m["t"] != "connected" || m["truncated"] != false {
		t.Fatalf("resume: %v", m)
	}
	waitData(t, c2, &d2, "echo:offline")
	if strings.Contains(d2.String(), "welcome") {
		t.Fatal("resume must not replay old output")
	}
	if err := c2.Write(context.Background(), websocket.MessageBinary, []byte("exit\n")); err != nil {
		t.Fatal(err)
	}
	for {
		m := next(t, c2, &d2)
		if m["t"] == "exit" {
			if m["code"].(float64) != 3 {
				t.Fatalf("exit code: %v", m)
			}
			break
		}
	}
	// Unknown session id.
	c3 := e.dial(t, "ok")
	send(t, c3, map[string]any{"t": "resume", "sessionId": "nope"})
	if m := next(t, c3, &d2); m["t"] != "error" || m["code"] != "session_ended" {
		t.Fatalf("resume unknown: %v", m)
	}
}

func TestWSChangedKeyIsBlocked(t *testing.T) {
	srv := sshtest.StartT(t, "pw")
	e := newWS(t)
	old := srv.Fingerprint()
	srv.RotateHostKey()
	c := e.dial(t, "ok")
	var data strings.Builder
	send(t, c, connectMsg(srv, old))
	m := next(t, c, &data)
	if m["t"] != "hostkey.verify" || m["known"] != "changed" {
		t.Fatalf("changed: %v", m)
	}
	m = next(t, c, &data)
	if m["t"] != "error" || m["code"] != "host_key_changed" {
		t.Fatalf("error: %v", m)
	}
	if len(e.m.List()) != 0 {
		t.Fatal("no session may exist")
	}
}

func TestWSWrongAnswerFingerprintIsRejected(t *testing.T) {
	srv := sshtest.StartT(t, "pw")
	e := newWS(t)
	c := e.dial(t, "ok")
	var data strings.Builder
	send(t, c, connectMsg(srv))
	next(t, c, &data) // hostkey.verify
	send(t, c, map[string]any{"t": "hostkey.accept", "fingerprint": "SHA256:other"})
	if m := next(t, c, &data); m["t"] != "error" || m["code"] != "host_key_rejected" {
		t.Fatalf("got %v", m)
	}
}

func TestWSBadAuth(t *testing.T) {
	srv := sshtest.StartT(t, "other")
	e := newWS(t)
	c := e.dial(t, "ok")
	var data strings.Builder
	send(t, c, connectMsg(srv, srv.Fingerprint()))
	if m := next(t, c, &data); m["t"] != "error" || m["code"] != "auth_failed" {
		t.Fatalf("got %v", m)
	}
}
