package tradingx

import (
	"context"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

func TestValidateAndBuildCLICommand(t *testing.T) {
	// Claude preset with model and ~/ workdir
	cmd, err := BuildCLICommand(AIConfig{
		Mode:       AIModeCLI,
		CLIHostID:  "srv-1",
		CLITool:    CLIToolClaude,
		CLIModel:   "claude-sonnet-4-5",
		CLIWorkdir: "~/docker-deployment/nyxholm",
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !strings.Contains(cmd, `cd -- "$HOME"/'docker-deployment/nyxholm'`) {
		t.Fatalf("missing expanded workdir in %q", cmd)
	}
	if !strings.Contains(cmd, `exec 'claude' '-p' '--output-format' 'text' '--model' 'claude-sonnet-4-5' '--max-turns' '1' '--tools' ''`) {
		t.Fatalf("unexpected claude command: %q", cmd)
	}

	// Claude preset respects user overrides for --max-turns / --tools in CLIExtraArgs
	claudeOverrideCmd, err := BuildCLICommand(AIConfig{
		Mode:         AIModeCLI,
		CLIHostID:    "srv-1",
		CLITool:      CLIToolClaude,
		CLIExtraArgs: "--max-turns 3 --tools Read",
	})
	if err != nil {
		t.Fatalf("unexpected claude override error: %v", err)
	}
	if strings.Count(claudeOverrideCmd, "--max-turns") != 1 || strings.Count(claudeOverrideCmd, "--tools") != 1 {
		t.Fatalf("expected single --max-turns and --tools in override command: %q", claudeOverrideCmd)
	}

	// Codex preset enforces --sandbox read-only and trailing '-'
	codexCmd, err := BuildCLICommand(AIConfig{
		Mode:      AIModeCLI,
		CLIHostID: "srv-1",
		CLITool:   CLIToolCodex,
		CLIModel:  "o3",
	})
	if err != nil {
		t.Fatalf("unexpected codex error: %v", err)
	}
	if !strings.Contains(codexCmd, `exec 'codex' 'exec' '--skip-git-repo-check' '--sandbox' 'read-only' '-m' 'o3' '-'`) {
		t.Fatalf("unexpected codex command: %q", codexCmd)
	}

	// Antigravity preset prefers `agy` and falls back to `antigravity`
	agyCmd, err := BuildCLICommand(AIConfig{
		Mode:      AIModeCLI,
		CLIHostID: "srv-1",
		CLITool:   CLIToolAntigravity,
	})
	if err != nil {
		t.Fatalf("unexpected antigravity error: %v", err)
	}
	if !strings.Contains(agyCmd, `command -v agy`) || !strings.Contains(agyCmd, `exec "$_agy" '-p'`) {
		t.Fatalf("unexpected antigravity command: %q", agyCmd)
	}

	// Antigravity must preserve `-p` when CLIExtraArgs contains other flags, and avoid duplicates when `-p` is provided
	agyExtraCmd, err := BuildCLICommand(AIConfig{
		Mode:         AIModeCLI,
		CLIHostID:    "srv-1",
		CLITool:      CLIToolAntigravity,
		CLIExtraArgs: "--verbose",
	})
	if err != nil {
		t.Fatalf("unexpected antigravity extra args error: %v", err)
	}
	if !strings.Contains(agyExtraCmd, `'-p'`) || !strings.Contains(agyExtraCmd, `'--verbose'`) {
		t.Fatalf("expected -p and --verbose in antigravity command: %q", agyExtraCmd)
	}
	agyDupCmd, err := BuildCLICommand(AIConfig{
		Mode:         AIModeCLI,
		CLIHostID:    "srv-1",
		CLITool:      CLIToolAntigravity,
		CLIExtraArgs: "-p --verbose",
	})
	if err != nil {
		t.Fatalf("unexpected antigravity -p extra args error: %v", err)
	}
	if strings.Count(agyDupCmd, `'-p'`) != 1 {
		t.Fatalf("expected single -p in antigravity command, got %q", agyDupCmd)
	}

	// Shell injection attempts must be rejected
	for _, bad := range []AIConfig{
		{Mode: AIModeCLI, CLIHostID: "srv-1", CLITool: CLIToolCustom, CLIBinary: "claude; rm -rf /"},
		{Mode: AIModeCLI, CLIHostID: "srv-1", CLITool: CLIToolClaude, CLIExtraArgs: "--foo $(whoami)"},
		{Mode: AIModeCLI, CLIHostID: "srv-1", CLITool: CLIToolClaude, CLIWorkdir: "/tmp; id"},
		{Mode: AIModeCLI, CLIHostID: "", CLITool: CLIToolClaude},
		{Mode: AIModeCLI, CLIHostID: "srv-1", CLITool: CLIToolCustom, CLIBinary: ""},
	} {
		if _, err := ValidateAIConfig(bad); err == nil {
			t.Fatalf("expected validation error for %+v", bad)
		}
	}
}

func TestParseCLIProbeAndStripANSI(t *testing.T) {
	raw := "\x1b[32mCLI|antigravity|antigravity|1|/home/fatan/.local/bin/antigravity|antigravity 1.4.2\x1b[0m\n" +
		"CLI|claude|claude|1|/usr/local/bin/claude|2.1.72 (Claude Code)\n" +
		"CLI|codex|codex|0||\n"
	got := ParseCLIProbeOutput(raw)
	if len(got) != 3 {
		t.Fatalf("expected 3 entries, got %d", len(got))
	}
	if !got[0].Found || got[0].Tool != CLIToolAntigravity || got[0].Path != "/home/fatan/.local/bin/antigravity" {
		t.Fatalf("unexpected entry 0: %+v", got[0])
	}
	if !got[1].Found || got[1].Version != "2.1.72 (Claude Code)" {
		t.Fatalf("unexpected entry 1: %+v", got[1])
	}
	if got[2].Found {
		t.Fatalf("expected codex not found: %+v", got[2])
	}
}

func TestLoadAndSaveAIConfigSQLite(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(ctx, t.TempDir()+"/nyx.db")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = st.Close() }()

	def, err := LoadAIConfig(ctx, st.DB)
	if err != nil {
		t.Fatal(err)
	}
	if def.Mode != AIModeHermes {
		t.Fatalf("expected default mode hermes, got %q", def.Mode)
	}

	saved, err := SaveAIConfig(ctx, st.DB, AIConfig{
		Mode:      AIModeCLI,
		CLIHostID: "host-vps",
		CLITool:   CLIToolAntigravity,
		CLIModel:  "gemini-2.5-pro",
	})
	if err != nil {
		t.Fatal(err)
	}
	if saved.UpdatedAt == 0 {
		t.Fatal("expected updatedAt to be populated")
	}

	reloaded, err := LoadAIConfig(ctx, st.DB)
	if err != nil {
		t.Fatal(err)
	}
	if reloaded.Mode != AIModeCLI || reloaded.CLIHostID != "host-vps" || reloaded.CLITool != CLIToolAntigravity || reloaded.CLIModel != "gemini-2.5-pro" {
		t.Fatalf("unexpected reloaded config: %+v", reloaded)
	}
}

func TestConnectProxyInternalAIHandlerPeerGated(t *testing.T) {
	p := NewConnectProxy(nil)
	p.SetAllowedPeerHost("trading-engine.internal")
	p.SetInternalHandler(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))

	// Unauthorized remote IP must be rejected with 403
	req := httptest.NewRequest(http.MethodPost, "/internal/trading/ai/advise", strings.NewReader(`{}`))
	req.RemoteAddr = "10.99.0.5:54321"
	rec := httptest.NewRecorder()
	p.ServeHTTP(rec, req)
	if rec.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for unauthorized peer, got %d", rec.Code)
	}

	// Non-internal POST path still rejected with 405
	req2 := httptest.NewRequest(http.MethodPost, "/other/path", nil)
	rec2 := httptest.NewRecorder()
	p.ServeHTTP(rec2, req2)
	if rec2.Code != http.StatusMethodNotAllowed {
		t.Fatalf("expected 405 for non-internal path, got %d", rec2.Code)
	}
}

func TestValidateAIConfigHermesProvider(t *testing.T) {
	cfg, err := ValidateAIConfig(AIConfig{Mode: AIModeHermes, HermesModel: "gemini-4-neon", HermesProvider: " openrouter "})
	if err != nil || cfg.HermesProvider != "openrouter" {
		t.Fatalf("provider kept: %v %q", err, cfg.HermesProvider)
	}
	cfg, _ = ValidateAIConfig(AIConfig{Mode: AIModeHermes, HermesProvider: "openrouter"})
	if cfg.HermesProvider != "" {
		t.Fatalf("provider must reset with empty model, got %q", cfg.HermesProvider)
	}
	if _, err := ValidateAIConfig(AIConfig{Mode: AIModeHermes, HermesModel: "m", HermesProvider: "bad provider!"}); err == nil {
		t.Fatal("expected invalid provider error")
	}
}

func TestAntigravityLargePromptAvoidsE2BIG(t *testing.T) {
	tmpDir := t.TempDir()
	binDir := filepath.Join(tmpDir, "bin")
	if err := os.MkdirAll(binDir, 0o755); err != nil {
		t.Fatal(err)
	}
	promptTmpDir := filepath.Join(tmpDir, "tmp")
	if err := os.MkdirAll(promptTmpDir, 0o755); err != nil {
		t.Fatal(err)
	}
	captureFile := filepath.Join(tmpDir, "captured_stdin.txt")
	captureArg := filepath.Join(tmpDir, "captured_arg.txt")

	mockAgy := filepath.Join(binDir, "agy")
	script := "#!/bin/sh\n" +
		"printf '%s' \"$2\" > " + ShellQuote(captureArg) + "\n" +
		"cat > " + ShellQuote(captureFile) + "\n"
	// #nosec G306 -- test fixture script needs execute permission
	if err := os.WriteFile(mockAgy, []byte(script), 0o700); err != nil {
		t.Fatal(err)
	}

	cmdStr, err := BuildCLICommand(AIConfig{
		Mode:      AIModeCLI,
		CLIHostID: "srv-1",
		CLITool:   CLIToolAntigravity,
		CLIBinary: mockAgy,
	})
	if err != nil {
		t.Fatalf("BuildCLICommand failed: %v", err)
	}

	// 1. Small prompt uses normal -p "<prompt>" path
	smallPrompt := "small trading prompt"
	cSmall := exec.Command("sh", "-c", cmdStr)
	cSmall.Env = append(os.Environ(), "TMPDIR="+promptTmpDir)
	cSmall.Stdin = strings.NewReader(smallPrompt)
	if out, err := cSmall.CombinedOutput(); err != nil {
		t.Fatalf("small prompt failed: %v (%s)", err, out)
	}
	gotArg, err := os.ReadFile(captureArg)
	if err != nil || string(gotArg) != smallPrompt {
		t.Fatalf("expected small prompt in -p arg, got %q err=%v", gotArg, err)
	}

	// 2. Large prompt (>128KB Linux MAX_ARG_STRLEN) must not fail with E2BIG and must deliver full content via stdin/file
	largePrompt := strings.Repeat("XAUUSD_BAR_", 15000) // ~165KB > 128KB
	cLarge := exec.Command("sh", "-c", cmdStr)
	cLarge.Env = append(os.Environ(), "TMPDIR="+promptTmpDir)
	cLarge.Stdin = strings.NewReader(largePrompt)
	if out, err := cLarge.CombinedOutput(); err != nil {
		t.Fatalf("large prompt (>128KB) failed (possible E2BIG): %v (%s)", err, out)
	}
	gotLargeStdin, err := os.ReadFile(captureFile)
	if err != nil || string(gotLargeStdin) != largePrompt {
		t.Fatalf("expected full %d-byte large prompt delivered on stdin, got %d bytes err=%v", len(largePrompt), len(gotLargeStdin), err)
	}
	gotLargeArg, err := os.ReadFile(captureArg)
	if err != nil || len(gotLargeArg) >= 1024 || len(gotLargeArg) == 0 {
		t.Fatalf("expected short -p arg for large prompt, got len=%d err=%v", len(gotLargeArg), err)
	}

	// Temp directory must be clean after execution
	entries, err := os.ReadDir(promptTmpDir)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 0 {
		t.Fatalf("expected prompt temp files to be cleaned up, found %d entries", len(entries))
	}
}
