package server

import (
	"archive/zip"
	"bytes"
	"encoding/base64"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx/sshtest"
)

func TestSftpThroughTheGateway(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	b := bearer(access)
	srvA, srvB := sshtest.StartT(t, "pw"), sshtest.StartT(t, "pw")
	srvA.Home, srvB.Home = t.TempDir(), t.TempDir()

	if r := h.do("POST", "/v1/sftp/connections", map[string]any{"hostId": "a", "hops": []any{hopBody(srvA, "pw", srvA.Fingerprint())}}, nil); r.status != 401 {
		t.Fatalf("no session: %d", r.status)
	}
	// Untrusted host keys never open a connection.
	if r := h.do("POST", "/v1/sftp/connections", map[string]any{"hostId": "a", "hops": []any{hopBody(srvA, "pw")}}, b); r.status != 502 {
		t.Fatalf("untrusted key: %d %s", r.status, r.body)
	}
	open := func(s *sshtest.Server, id string) string {
		r := h.do("POST", "/v1/sftp/connections", map[string]any{"hostId": id, "label": id, "hops": []any{hopBody(s, "pw", s.Fingerprint())}}, b)
		if r.status != 200 {
			t.Fatalf("open: %d %s", r.status, r.body)
		}
		return r.json(t)["id"].(string)
	}
	a, bb := open(srvA, "a"), open(srvB, "b")
	if r := h.do("POST", "/v1/sftp/nope/list", map[string]any{}, b); r.status != 404 {
		t.Fatalf("unknown connection: %d", r.status)
	}

	_ = os.WriteFile(filepath.Join(srvA.Home, "notes.txt"), []byte("hello"), 0o644)
	list := h.do("POST", "/v1/sftp/"+a+"/list", map[string]any{"path": ""}, b).json(t)
	ents := list["entries"].([]any)
	if len(ents) != 1 || ents[0].(map[string]any)["name"] != "notes.txt" {
		t.Fatalf("list: %v", list)
	}
	if r := h.do("POST", "/v1/sftp/"+a+"/list", map[string]any{"path": "/definitely/missing"}, b); r.status != 404 {
		t.Fatalf("missing dir: %d", r.status)
	}
	for _, step := range []struct {
		op   string
		body map[string]any
	}{
		{"mkdir", map[string]any{"path": "d/e", "parents": true}},
		{"rename", map[string]any{"from": "notes.txt", "to": "d/notes.txt"}},
		{"chmod", map[string]any{"path": "d/notes.txt", "mode": 0o600}},
	} {
		if r := h.do("POST", "/v1/sftp/"+a+"/"+step.op, step.body, b); r.status != 200 {
			t.Fatalf("%s: %d %s", step.op, r.status, r.body)
		}
	}
	if r := h.do("POST", "/v1/sftp/"+a+"/remove", map[string]any{"path": "/"}, b); r.status != 400 {
		t.Fatalf("root removal must be refused: %d", r.status)
	}

	// Editor: read, conflict, save.
	rd := h.do("POST", "/v1/sftp/"+a+"/read", map[string]any{"path": "d/notes.txt"}, b).json(t)
	if dec, _ := base64.StdEncoding.DecodeString(rd["data"].(string)); string(dec) != "hello" {
		t.Fatalf("read: %v", rd)
	}
	time.Sleep(1100 * time.Millisecond)
	_ = os.WriteFile(filepath.Join(srvA.Home, "d/notes.txt"), []byte("external edit"), 0o600)
	stale := map[string]any{"path": "d/notes.txt", "data": base64.StdEncoding.EncodeToString([]byte("mine")), "expectSize": rd["size"], "expectMtime": rd["mtime"]}
	if r := h.do("POST", "/v1/sftp/"+a+"/write", stale, b); r.status != 409 {
		t.Fatalf("stale save must conflict: %d", r.status)
	}
	if got, _ := os.ReadFile(filepath.Join(srvA.Home, "d/notes.txt")); string(got) != "external edit" {
		t.Fatal("conflicting save wrote anyway")
	}
	rd = h.do("POST", "/v1/sftp/"+a+"/read", map[string]any{"path": "d/notes.txt"}, b).json(t)
	fresh := map[string]any{"path": "d/notes.txt", "data": base64.StdEncoding.EncodeToString([]byte("mine")), "expectSize": rd["size"], "expectMtime": rd["mtime"]}
	if r := h.do("POST", "/v1/sftp/"+a+"/write", fresh, b); r.status != 200 {
		t.Fatalf("save: %d %s", r.status, r.body)
	}

	// Resumable upload, then streamed download and folder zip.
	oct := map[string]string{"Authorization": "Bearer " + access, "Content-Type": "application/octet-stream"}
	up := func(off int, data []byte) int {
		res, body := h.raw("PUT", "/v1/sftp/"+a+"/upload?path=up.bin&offset="+strconv.Itoa(off), data, oct)
		_ = body
		return res.StatusCode
	}
	if up(0, bytes.Repeat([]byte("a"), 100)) != 200 || up(100, bytes.Repeat([]byte("b"), 50)) != 200 {
		t.Fatal("chunks")
	}
	if up(100, []byte("replay")) != 409 {
		t.Fatal("a replayed chunk must conflict")
	}
	res, body := h.raw("GET", "/v1/sftp/"+a+"/download?path=up.bin&offset=100", nil, b)
	if res.StatusCode != 200 || string(body) != strings.Repeat("b", 50) || !strings.Contains(res.Header.Get("Content-Disposition"), "up.bin") {
		t.Fatalf("download: %d %q %v", res.StatusCode, body, res.Header)
	}
	_ = os.MkdirAll(filepath.Join(srvA.Home, "site"), 0o755)
	_ = os.WriteFile(filepath.Join(srvA.Home, "site/index.html"), []byte("<h1>x</h1>"), 0o644)
	res, body = h.raw("GET", "/v1/sftp/"+a+"/zip?path=site", nil, b)
	zr, err := zip.NewReader(bytes.NewReader(body), int64(len(body)))
	if res.StatusCode != 200 || err != nil || len(zr.File) < 1 || !strings.Contains(res.Header.Get("Content-Disposition"), "site.zip") {
		t.Fatalf("zip: %d %v", res.StatusCode, err)
	}
	if res, _ := h.raw("GET", "/v1/sftp/"+a+"/zip?path=up.bin", nil, b); res.StatusCode != 400 {
		t.Fatalf("zip of a file: %d", res.StatusCode)
	}

	// Server-side transfer host -> host, listed and finished.
	tr := h.do("POST", "/v1/sftp/transfers", map[string]any{"src": map[string]any{"kind": "host", "connId": a, "path": "site"}, "dst": map[string]any{"kind": "host", "connId": bb, "path": "copied"}}, b)
	if tr.status != 200 {
		t.Fatalf("transfer: %d %s", tr.status, tr.body)
	}
	var state string
	for i := 0; i < 100 && state != "done"; i++ {
		items := h.do("GET", "/v1/sftp/transfers", nil, b).json(t)["items"].([]any)
		if len(items) == 1 {
			state = items[0].(map[string]any)["state"].(string)
		}
		time.Sleep(50 * time.Millisecond)
	}
	if got, _ := os.ReadFile(filepath.Join(srvB.Home, "copied/index.html")); state != "done" || string(got) != "<h1>x</h1>" {
		t.Fatalf("transfer state %q content %q", state, got)
	}
	if r := h.do("POST", "/v1/sftp/transfers", map[string]any{"src": map[string]any{"kind": "r2", "path": "a"}, "dst": map[string]any{"kind": "r2", "path": "b"}}, b); r.status != 400 {
		t.Fatalf("r2 to r2: %d", r.status)
	}

	// Sync: the dry run never writes; deleting needs step-up.
	_ = os.MkdirAll(filepath.Join(srvB.Home, "mirror"), 0o755)
	_ = os.WriteFile(filepath.Join(srvB.Home, "mirror/stale.txt"), []byte("x"), 0o644)
	src := map[string]any{"kind": "host", "connId": a, "path": "site"}
	dst := map[string]any{"kind": "host", "connId": bb, "path": "mirror"}
	plan := h.do("POST", "/v1/sftp/sync/plan", map[string]any{"src": src, "dst": dst, "deleteExtra": true}, b).json(t)["items"].([]any)
	if len(plan) != 2 {
		t.Fatalf("plan: %v", plan)
	}
	if _, err := os.Stat(filepath.Join(srvB.Home, "mirror/index.html")); err == nil {
		t.Fatal("dry run wrote")
	}
	if r := h.do("POST", "/v1/sftp/sync/run", map[string]any{"src": src, "dst": dst, "deleteExtra": true}, b); r.status != 403 && r.status != 401 {
		t.Fatalf("sync with deletions needs step-up: %d", r.status)
	}
	hdr := bearer(access)
	hdr["X-StepUp"] = h.stepUp(va, access)
	if r := h.do("POST", "/v1/sftp/sync/run", map[string]any{"src": src, "dst": dst, "deleteExtra": true}, hdr); r.status != 200 || r.json(t)["deleted"].(float64) != 1 {
		t.Fatalf("sync run: %d %s", r.status, r.body)
	}
	if r := h.do("PUT", "/v1/sftp/settings", map[string]any{"parallel": 9}, b); r.status != 400 {
		t.Fatalf("parallel bound: %d", r.status)
	}
	if r := h.do("PUT", "/v1/sftp/settings", map[string]any{"parallel": 2}, b); r.status != 200 {
		t.Fatalf("parallel: %d", r.status)
	}
	if au := string(h.do("GET", "/v1/audit?action=sftp.remove", nil, b).body); !strings.Contains(au, "sftp.remove") {
		t.Fatalf("file operations are audited: %s", au)
	}
	if r := h.do("DELETE", "/v1/sftp/connections/"+a, nil, b); r.status != 204 {
		t.Fatalf("close: %d", r.status)
	}
	if r := h.do("POST", "/v1/sftp/"+a+"/list", map[string]any{}, b); r.status != 404 {
		t.Fatalf("closed connection: %d", r.status)
	}
}

func TestForwardsThroughTheGateway(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	b := bearer(access)
	srv := sshtest.StartT(t, "pw")
	body := map[string]any{"type": "D", "label": "socks", "autoStart": false, "hops": []any{hopBody(srv, "pw", srv.Fingerprint())}}
	if r := h.do("POST", "/v1/forwards", body, b); r.status == 200 {
		t.Fatal("saving a forward needs step-up")
	}
	hdr := bearer(access)
	hdr["X-StepUp"] = h.stepUp(va, access)
	if r := h.do("POST", "/v1/forwards", map[string]any{"type": "L", "hops": []any{hopBody(srv, "pw", srv.Fingerprint())}}, hdr); r.status != 400 {
		t.Fatalf("local forward needs a destination: %d", r.status)
	}
	if r := h.do("POST", "/v1/forwards", map[string]any{"type": "D", "hops": []any{hopBody(srv, "pw")}}, hdr); r.status != 400 {
		t.Fatalf("unknown host key: %d", r.status)
	}
	r := h.do("POST", "/v1/forwards", body, hdr)
	if r.status != 200 {
		t.Fatalf("create: %d %s", r.status, r.body)
	}
	id := r.json(t)["id"].(string)
	if r := h.do("POST", "/v1/forwards/"+id+"/start", nil, b); r.status != 200 {
		t.Fatalf("start: %d %s", r.status, r.body)
	}
	items := h.do("GET", "/v1/forwards", nil, b).json(t)["items"].([]any)
	if len(items) != 1 || items[0].(map[string]any)["state"] != "running" || !strings.HasPrefix(items[0].(map[string]any)["listening"].(string), "127.0.0.1:") {
		t.Fatalf("running: %v", items)
	}
	if strings.Contains(string(h.do("GET", "/v1/forwards", nil, b).body), "pw") {
		t.Fatal("credentials never leave the gateway")
	}
	if r := h.do("POST", "/v1/forwards/"+id+"/stop", nil, b); r.status != 200 {
		t.Fatal("stop")
	}
	if r := h.do("DELETE", "/v1/forwards/"+id, nil, b); r.status != 204 {
		t.Fatal("delete")
	}
	// /fwd is behind the Access gate even though it is not part of the OpenAPI surface.
	res, _ := h.raw("GET", "/fwd/"+id+"/", nil, nil)
	if res.StatusCode != 404 {
		t.Fatalf("unknown forward: %d", res.StatusCode)
	}
}
