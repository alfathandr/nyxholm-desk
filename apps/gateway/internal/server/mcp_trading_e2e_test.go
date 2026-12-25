package server

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// Nilai palsu yang ditanam di engine. Tidak satu pun boleh muncul utuh di hasil MCP, log, atau event.
const (
	e2eExnessKey    = "EXN-E2E-FAKE-KEY-7f3a9c41"
	e2eExnessSecret = "EXN-E2E-FAKE-SECRET-91b2d4e8"
	e2eHermesKey    = "HERMES-E2E-FAKE-77aa9031"
	e2ePhoneA       = "+6281234567890"
	e2ePhoneB       = "081298765432"
	e2eMarker       = "PENANDA-E2E-MCP"
)

// enginePython finds the trading-engine virtualenv; the test is skipped when it is missing.
func enginePython(t *testing.T) (string, string) {
	t.Helper()
	dir, err := filepath.Abs(filepath.Join("..", "..", "..", "trading-engine"))
	if err != nil {
		t.Skipf("trading-engine dir: %v", err)
	}
	py := os.Getenv("NYX_ENGINE_PYTHON")
	if py == "" {
		py = filepath.Join(dir, ".venv", "bin", "python")
	}
	if _, err := os.Stat(py); err != nil {
		t.Skipf("venv trading-engine tidak ada (%s); set NYX_ENGINE_PYTHON untuk uji e2e MCP", py)
	}
	return py, dir
}

// startRealEngine runs apps/trading-engine/tests/mcp_e2e_engine.py and returns its base URL and log buffer.
func startRealEngine(t *testing.T, py, dir string) (string, *lockedBuffer) {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	cmd := exec.CommandContext(ctx, py, "tests/mcp_e2e_engine.py", t.TempDir()) // #nosec G204 -- test-only fixed script
	cmd.Dir = dir
	cmd.Env = append(os.Environ(),
		"NYX_E2E_EXNESS_KEY="+e2eExnessKey, "NYX_E2E_EXNESS_SECRET="+e2eExnessSecret, "NYX_E2E_HERMES_KEY="+e2eHermesKey,
		"PYTHONDONTWRITEBYTECODE=1",
	)
	logs := &lockedBuffer{}
	cmd.Stderr = logs
	out, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		cancel()
		t.Fatal(err)
	}
	t.Cleanup(func() {
		_ = cmd.Process.Signal(os.Interrupt)
		done := make(chan struct{})
		go func() { _ = cmd.Wait(); close(done) }()
		select {
		case <-done:
		case <-time.After(10 * time.Second):
			cancel()
			<-done
		}
		cancel()
	})
	portCh := make(chan string, 1)
	go func() {
		sc := bufio.NewScanner(out)
		for sc.Scan() {
			line := sc.Text()
			_, _ = logs.Write([]byte(line + "\n"))
			if p, ok := strings.CutPrefix(line, "PORT "); ok {
				portCh <- p
			}
		}
	}()
	var base string
	select {
	case p := <-portCh:
		base = "http://127.0.0.1:" + p
	case <-time.After(90 * time.Second):
		t.Fatalf("engine tidak mencetak port: %s", logs.String())
	}
	deadline := time.Now().Add(60 * time.Second)
	for {
		res, err := http.Get(base + "/healthz") // #nosec G107 -- loopback test server
		if err == nil {
			_ = res.Body.Close()
			if res.StatusCode == 200 {
				break
			}
		}
		if time.Now().After(deadline) {
			t.Fatalf("engine tidak sehat: %v %s", err, logs.String())
		}
		time.Sleep(100 * time.Millisecond)
	}
	return base, logs
}

// runBridge feeds JSON-RPC lines to scripts/mcp_stdio_bridge.py and returns the decoded stdout messages by id.
func runBridge(t *testing.T, py, dir, url, token string, lines ...string) (map[float64]map[string]any, string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, py, "scripts/mcp_stdio_bridge.py") // #nosec G204 -- test-only fixed script
	cmd.Dir = dir
	cmd.Env = append(os.Environ(), "NYX_MCP_URL="+url, "NYX_MCP_TOKEN="+token, "NYX_MCP_TIMEOUT=60")
	cmd.Stdin = strings.NewReader(strings.Join(lines, "\n") + "\n")
	var stdout, stderr bytes.Buffer
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	if err := cmd.Run(); err != nil {
		t.Fatalf("bridge: %v\nstderr: %s", err, stderr.String())
	}
	got := map[float64]map[string]any{}
	for _, l := range strings.Split(strings.TrimSpace(stdout.String()), "\n") {
		if l == "" {
			continue
		}
		var m map[string]any
		if err := json.Unmarshal([]byte(l), &m); err != nil {
			t.Fatalf("bridge output bukan JSON: %q", l)
		}
		if m["jsonrpc"] != "2.0" {
			t.Fatalf("bridge output bukan JSON-RPC: %q", l)
		}
		id, _ := m["id"].(float64)
		got[id] = m
	}
	return got, stdout.String() + "\n" + stderr.String()
}

func rpcLine(id int, method string, params any) string {
	b, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": id, "method": method, "params": params})
	return string(b)
}

const initLine = `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"e2e","version":"1"}}}`
const initializedLine = `{"jsonrpc":"2.0","method":"notifications/initialized"}`

func assertNoLeak(t *testing.T, where, s string, extra ...string) {
	t.Helper()
	bad := append([]string{e2eExnessKey, e2eExnessSecret, e2eHermesKey, "6281234567890", "081298765432"}, extra...)
	for _, b := range bad {
		if b != "" && strings.Contains(s, b) {
			t.Fatalf("%s bocor %q:\n%s", where, b, s)
		}
	}
}

// TestTradingMCPEndToEndRealEngineAndStdioBridge runs the stdio bridge against the real gateway (token, scope,
// redaction) in front of the real trading-engine process (router /mcp/trading, provider, engine redaction).
func TestTradingMCPEndToEndRealEngineAndStdioBridge(t *testing.T) {
	py, dir := enginePython(t)
	engineURL, engineLogs := startRealEngine(t, py, dir)

	sink := &lockedBuffer{}
	testLogSink = sink
	t.Cleanup(func() { testLogSink = nil })
	h := newTradingHarness(t, engineURL)
	_, access := h.onboard()
	mcpURL := h.srv.URL + "/mcp/trading"

	// Token read-only dan token dengan izin tulis.
	ro := h.do("POST", "/v1/trading/mcp/tokens", map[string]any{"name": "Claude Desktop", "scope": "read_only"}, bearer(access))
	if ro.status != 201 {
		t.Fatalf("token ro: %d %s", ro.status, ro.body)
	}
	roToken := ro.json(t)["token"].(string)
	roID := ro.json(t)["tokenInfo"].(map[string]any)["id"].(string)
	rw := h.do("POST", "/v1/trading/mcp/tokens", map[string]any{"name": "Riset", "scope": "read_backtest_proposals"}, bearer(access))
	rwToken := rw.json(t)["token"].(string)
	rwID := rw.json(t)["tokenInfo"].(map[string]any)["id"].(string)

	// Data runtime berisi secret palsu, nomor telepon, token sesi login, dan token MCP itu sendiri.
	seed := map[string]any{
		"scope": "general",
		"markdown": fmt.Sprintf("# Usulan %s\n\nKontak %s atau %s. Kunci %s rahasia %s. Sesi %s. Token %s. Hermes %s.",
			e2eMarker, e2ePhoneA, e2ePhoneB, e2eExnessKey, e2eExnessSecret, access, roToken, e2eHermesKey),
		"rationale": fmt.Sprintf("Authorization: Bearer %s, telepon %s", access, e2ePhoneA),
		"createdBy": "e2e",
	}
	sb, _ := json.Marshal(seed)
	res, err := http.Post(engineURL+"/v1/trading/strategies/proposals", "application/json", bytes.NewReader(sb)) // #nosec G107 -- loopback
	if err != nil {
		t.Fatal(err)
	}
	_ = res.Body.Close()
	if res.StatusCode != 201 {
		t.Fatalf("seed proposal: %d", res.StatusCode)
	}

	// 1. Bridge stdio, token read-only: initialize, tools/list, tools/call baca, tools/call tulis ditolak.
	got, raw := runBridge(t, py, dir, mcpURL, roToken,
		initLine, initializedLine,
		rpcLine(2, "tools/list", map[string]any{}),
		rpcLine(3, "tools/call", map[string]any{"name": "get_all_strategies", "arguments": map[string]any{}}),
		rpcLine(4, "tools/call", map[string]any{"name": "propose_strategy_update", "arguments": map[string]any{"scope": "general", "markdown": "# x", "rationale": "x"}}),
		rpcLine(5, "tools/call", map[string]any{"name": "run_backtest_simulation", "arguments": map[string]any{"params": map[string]any{}}}),
		rpcLine(6, "ping", map[string]any{}),
	)
	assertNoLeak(t, "keluaran bridge read-only", raw, access, roToken, rwToken)

	initRes, _ := got[1]["result"].(map[string]any)
	if initRes == nil || initRes["protocolVersion"] != "2025-06-18" || initRes["serverInfo"].(map[string]any)["name"] != "nyxholm-trading" {
		t.Fatalf("initialize: %v", got[1])
	}
	tools, _ := got[2]["result"].(map[string]any)["tools"].([]any)
	if len(tools) != 18 {
		t.Fatalf("tools/list: %d tool", len(tools))
	}
	call, _ := got[3]["result"].(map[string]any)
	if call == nil || call["isError"] != false {
		t.Fatalf("tools/call get_all_strategies: %v", got[3])
	}
	text := call["content"].([]any)[0].(map[string]any)["text"].(string)
	if !strings.Contains(text, e2eMarker) || !strings.Contains(text, "[disamarkan]") || !strings.Contains(text, "+6281*******90") {
		t.Fatalf("hasil tool tidak memuat data runtime yang disamarkan: %s", text)
	}
	for _, id := range []float64{4, 5} {
		e, _ := got[id]["error"].(map[string]any)
		if e == nil || e["code"].(float64) != -32001 || e["message"] != "scope tidak mengizinkan" {
			t.Fatalf("tool tulis dengan scope read_only harus ditolak: %v", got[id])
		}
		if d := e["data"].(map[string]any); d["scope"] != "read_only" || d["required"] != "read_backtest_proposals" {
			t.Fatalf("detail penolakan scope: %v", d)
		}
	}
	if _, ok := got[6]["result"]; !ok {
		t.Fatalf("ping: %v", got[6])
	}

	// 2. Token dengan scope tulis: header scope dari klien diabaikan, scope dari Gateway yang berlaku.
	got, raw = runBridge(t, py, dir, mcpURL, rwToken,
		initLine,
		rpcLine(2, "tools/call", map[string]any{"name": "propose_strategy_update", "arguments": map[string]any{
			"scope": "general", "markdown": "# Usulan dari MCP\n\nTunggu konfirmasi M5.", "rationale": "uji e2e scope tulis"}}),
	)
	assertNoLeak(t, "keluaran bridge scope tulis", raw, access, roToken, rwToken)
	w, _ := got[2]["result"].(map[string]any)
	if w == nil || w["isError"] != false {
		t.Fatalf("propose_strategy_update scope tulis: %v", got[2])
	}
	prop := w["structuredContent"].(map[string]any)["proposal"].(map[string]any)
	if prop["status"] != "pending" || prop["createdBy"] != "mcp:"+rwID {
		t.Fatalf("proposal: %v", prop)
	}

	// 3. Token salah: HTTP 401 dan bridge mengubahnya menjadi error JSON-RPC yang jelas.
	resp := mcpReq(t, "POST", h.srv.URL, "nyx_mcp_"+strings.Repeat("Z", 40), initLine, map[string]string{"Content-Type": "application/json"})
	_ = resp.Body.Close()
	if resp.StatusCode != 401 {
		t.Fatalf("token salah: %d", resp.StatusCode)
	}
	got, _ = runBridge(t, py, dir, mcpURL, "nyx_mcp_"+strings.Repeat("Z", 40), initLine)
	if e, _ := got[1]["error"].(map[string]any); e == nil || !strings.Contains(e["message"].(string), "HTTP 401") {
		t.Fatalf("bridge token salah: %v", got[1])
	}

	// 4. Token dicabut: ditolak 401, termasuk untuk sesi MCP yang sudah dibuka.
	open := mcpReq(t, "POST", h.srv.URL, roToken, initLine, map[string]string{"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
	sid := open.Header.Get("Mcp-Session-Id")
	_ = open.Body.Close()
	if open.StatusCode != 200 || sid == "" {
		t.Fatalf("initialize langsung: %d %q", open.StatusCode, sid)
	}
	if rv := h.do("POST", "/v1/trading/mcp/tokens/"+roID+"/revoke", nil, bearer(access)); rv.status != 200 {
		t.Fatalf("revoke: %d %s", rv.status, rv.body)
	}
	resp = mcpReq(t, "POST", h.srv.URL, roToken, rpcLine(2, "tools/list", map[string]any{}), map[string]string{
		"Content-Type": "application/json", "Mcp-Session-Id": sid, "MCP-Protocol-Version": "2025-06-18"})
	_ = resp.Body.Close()
	if resp.StatusCode != 401 {
		t.Fatalf("token dicabut: %d", resp.StatusCode)
	}
	got, _ = runBridge(t, py, dir, mcpURL, roToken, initLine)
	if e, _ := got[1]["error"].(map[string]any); e == nil || !strings.Contains(e["message"].(string), "dicabut") {
		t.Fatalf("bridge token dicabut: %v", got[1])
	}

	// 5. Status, log Gateway, dan log engine tidak memuat secret, telepon, token sesi, atau token MCP.
	st := h.do("GET", "/v1/trading/mcp/status", nil, bearer(access))
	if st.status != 200 || st.json(t)["serverReachable"] != true {
		t.Fatalf("status: %d %s", st.status, st.body)
	}
	assertNoLeak(t, "status MCP", string(st.body), access, roToken, rwToken)
	list := h.do("GET", "/v1/trading/mcp/tokens", nil, bearer(access))
	assertNoLeak(t, "daftar token", string(list.body), roToken, rwToken)
	assertNoLeak(t, "log gateway", sink.String(), access, roToken, rwToken)
	time.Sleep(200 * time.Millisecond) // beri waktu log engine terakhir ditulis
	assertNoLeak(t, "log engine", engineLogs.String(), access, roToken, rwToken)
	if !strings.Contains(engineLogs.String(), "mcp_tool_call tool=get_all_strategies scope=read_only") {
		t.Fatalf("log engine tidak mencatat panggilan tool: %s", engineLogs.String())
	}
}
