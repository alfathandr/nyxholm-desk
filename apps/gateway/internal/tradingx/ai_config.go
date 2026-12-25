package tradingx

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"time"
)

// Supported Trading AI runtime modes.
const (
	AIModeHermes = "hermes"
	AIModeCLI    = "cli"
)

// Supported subscription CLI tool presets.
const (
	CLIToolAntigravity = "antigravity"
	CLIToolClaude      = "claude"
	CLIToolCodex       = "codex"
	CLIToolCustom      = "custom"
)

// AIConfig persists the active AI backend for XAU/USD Live Chat and On-Demand Bot Layer 2.
type AIConfig struct {
	Mode            string `json:"mode"`            // "hermes" | "cli"
	HermesProfileID string `json:"hermesProfileId"` // stored Hermes profile ID ("" = default profile)
	HermesModel     string `json:"hermesModel"`     // optional model override
	HermesProvider  string `json:"hermesProvider"`  // optional provider paired with HermesModel ("" = profile default)
	CLIHostID       string `json:"cliHostId"`       // monitored SSH host ID
	CLITool         string `json:"cliTool"`         // "antigravity" | "claude" | "codex" | "custom"
	CLIBinary       string `json:"cliBinary"`       // optional binary path override
	CLIModel        string `json:"cliModel"`        // optional --model/-m flag
	CLIExtraArgs    string `json:"cliExtraArgs"`    // optional safe extra CLI flags
	CLIWorkdir      string `json:"cliWorkdir"`      // optional remote working directory
	UpdatedAt       int64  `json:"updatedAt"`       // unix seconds
}

// CLIPreset describes a built-in subscription AI CLI preset shown in the Trading UI.
type CLIPreset struct {
	ID            string `json:"id"`
	Label         string `json:"label"`
	DefaultBinary string `json:"defaultBinary"`
	Description   string `json:"description"`
}

// DetectedCLI reports whether a CLI tool was found on the target SSH host.
type DetectedCLI struct {
	Tool    string `json:"tool"`
	Binary  string `json:"binary"`
	Found   bool   `json:"found"`
	Path    string `json:"path,omitempty"`
	Version string `json:"version,omitempty"`
}

// AIMessage represents one turn in a Trading AI conversation.
type AIMessage struct {
	Role    string `json:"role"`
	Content string `json:"content"`
}

var (
	// ErrInvalidAIConfig indicates invalid Trading AI configuration parameters.
	ErrInvalidAIConfig = errors.New("tradingx: invalid ai config")

	safeBinaryRe  = regexp.MustCompile(`^[A-Za-z0-9._/@~+-]{1,160}$`)
	safeModelRe   = regexp.MustCompile(`^[A-Za-z0-9._:/@-]{1,120}$`)
	safeWorkdirRe = regexp.MustCompile(`^[A-Za-z0-9._/~+-][A-Za-z0-9._/~ +()-]{0,200}$`)
	ansiEscapeRe  = regexp.MustCompile(`\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)`)
)

// DefaultAIConfig returns the baseline configuration (Hermes default profile).
func DefaultAIConfig() AIConfig {
	return AIConfig{
		Mode:    AIModeHermes,
		CLITool: CLIToolClaude,
	}
}

// CLIPresets returns the supported CLI presets for the UI selector.
func CLIPresets() []CLIPreset {
	return []CLIPreset{
		{
			ID:            CLIToolAntigravity,
			Label:         "Antigravity CLI (agy)",
			DefaultBinary: "agy",
			Description:   "Antigravity CLI via SSH (agy / antigravity, stdin prompt)",
		},
		{
			ID:            CLIToolClaude,
			Label:         "Claude Code CLI",
			DefaultBinary: "claude",
			Description:   "Claude Pro/Max subscription CLI (claude -p --output-format text)",
		},
		{
			ID:            CLIToolCodex,
			Label:         "OpenAI Codex CLI",
			DefaultBinary: "codex",
			Description:   "ChatGPT Plus/Pro Codex CLI (codex exec --sandbox read-only -)",
		},
		{
			ID:            CLIToolCustom,
			Label:         "Custom CLI",
			DefaultBinary: "",
			Description:   "Any installed AI CLI binary (e.g. gemini, opencode) reading stdin",
		},
	}
}

func hasShellMetachar(s string) bool {
	return strings.ContainsAny(s, ";|&$`()<>\\\n\r\x00'\"")
}

// ShellQuote wraps s in POSIX single quotes safely.
func ShellQuote(s string) string {
	return "'" + strings.ReplaceAll(s, "'", `'\''`) + "'"
}

// ValidateAIConfig normalizes and strictly validates an AIConfig before saving or execution.
func ValidateAIConfig(in AIConfig) (AIConfig, error) {
	cfg := AIConfig{
		Mode:            strings.ToLower(strings.TrimSpace(in.Mode)),
		HermesProfileID: strings.TrimSpace(in.HermesProfileID),
		HermesModel:     strings.TrimSpace(in.HermesModel),
		HermesProvider:  strings.TrimSpace(in.HermesProvider),
		CLIHostID:       strings.TrimSpace(in.CLIHostID),
		CLITool:         strings.ToLower(strings.TrimSpace(in.CLITool)),
		CLIBinary:       strings.TrimSpace(in.CLIBinary),
		CLIModel:        strings.TrimSpace(in.CLIModel),
		CLIExtraArgs:    strings.TrimSpace(in.CLIExtraArgs),
		CLIWorkdir:      strings.TrimSpace(in.CLIWorkdir),
		UpdatedAt:       in.UpdatedAt,
	}
	if cfg.Mode == "" {
		cfg.Mode = AIModeHermes
	}
	if cfg.Mode != AIModeHermes && cfg.Mode != AIModeCLI {
		return AIConfig{}, fmt.Errorf("%w: mode must be 'hermes' or 'cli'", ErrInvalidAIConfig)
	}
	if len(cfg.HermesProfileID) > 120 {
		return AIConfig{}, fmt.Errorf("%w: hermesProfileId too long", ErrInvalidAIConfig)
	}
	if cfg.HermesModel != "" && !safeModelRe.MatchString(cfg.HermesModel) {
		return AIConfig{}, fmt.Errorf("%w: invalid hermesModel", ErrInvalidAIConfig)
	}
	if cfg.HermesProvider != "" && !safeModelRe.MatchString(cfg.HermesProvider) {
		return AIConfig{}, fmt.Errorf("%w: invalid hermesProvider", ErrInvalidAIConfig)
	}
	if cfg.HermesModel == "" {
		cfg.HermesProvider = ""
	}
	if cfg.CLITool == "" {
		cfg.CLITool = CLIToolClaude
	}
	switch cfg.CLITool {
	case CLIToolAntigravity, CLIToolClaude, CLIToolCodex, CLIToolCustom:
	default:
		return AIConfig{}, fmt.Errorf("%w: unsupported cliTool %q", ErrInvalidAIConfig, cfg.CLITool)
	}
	if cfg.CLIBinary != "" && (!safeBinaryRe.MatchString(cfg.CLIBinary) || strings.Contains(cfg.CLIBinary, "..")) {
		return AIConfig{}, fmt.Errorf("%w: invalid cliBinary path", ErrInvalidAIConfig)
	}
	if cfg.CLIModel != "" && !safeModelRe.MatchString(cfg.CLIModel) {
		return AIConfig{}, fmt.Errorf("%w: invalid cliModel", ErrInvalidAIConfig)
	}
	if cfg.CLIExtraArgs != "" && (len(cfg.CLIExtraArgs) > 240 || hasShellMetachar(cfg.CLIExtraArgs)) {
		return AIConfig{}, fmt.Errorf("%w: cliExtraArgs contains disallowed characters", ErrInvalidAIConfig)
	}
	if cfg.CLIWorkdir != "" && (!safeWorkdirRe.MatchString(cfg.CLIWorkdir) || strings.Contains(cfg.CLIWorkdir, "..") || hasShellMetachar(cfg.CLIWorkdir)) {
		return AIConfig{}, fmt.Errorf("%w: invalid cliWorkdir", ErrInvalidAIConfig)
	}
	if cfg.Mode == AIModeCLI {
		if cfg.CLIHostID == "" {
			return AIConfig{}, fmt.Errorf("%w: cliHostId is required for CLI mode", ErrInvalidAIConfig)
		}
		if cfg.CLITool == CLIToolCustom && cfg.CLIBinary == "" {
			return AIConfig{}, fmt.Errorf("%w: cliBinary is required for custom CLI tool", ErrInvalidAIConfig)
		}
	}
	return cfg, nil
}

// LoadAIConfig reads the singleton Trading AI configuration from SQLite (or defaults if unset).
func LoadAIConfig(ctx context.Context, db *sql.DB) (AIConfig, error) {
	if db == nil {
		return DefaultAIConfig(), nil
	}
	var cfg AIConfig
	err := db.QueryRowContext(ctx, `
		SELECT mode, hermes_profile_id, hermes_model, hermes_provider, cli_host_id, cli_tool,
		       cli_binary, cli_model, cli_extra_args, cli_workdir, updated_at
		FROM trading_ai_config WHERE id = 1`,
	).Scan(
		&cfg.Mode, &cfg.HermesProfileID, &cfg.HermesModel, &cfg.HermesProvider, &cfg.CLIHostID, &cfg.CLITool,
		&cfg.CLIBinary, &cfg.CLIModel, &cfg.CLIExtraArgs, &cfg.CLIWorkdir, &cfg.UpdatedAt,
	)
	if errors.Is(err, sql.ErrNoRows) {
		return DefaultAIConfig(), nil
	}
	if err != nil {
		return DefaultAIConfig(), err
	}
	return cfg, nil
}

// SaveAIConfig validates and persists the singleton Trading AI configuration to SQLite.
func SaveAIConfig(ctx context.Context, db *sql.DB, in AIConfig) (AIConfig, error) {
	cfg, err := ValidateAIConfig(in)
	if err != nil {
		return AIConfig{}, err
	}
	cfg.UpdatedAt = time.Now().Unix()
	if db == nil {
		return cfg, nil
	}
	_, err = db.ExecContext(ctx, `
		INSERT INTO trading_ai_config (
			id, mode, hermes_profile_id, hermes_model, hermes_provider, cli_host_id, cli_tool,
			cli_binary, cli_model, cli_extra_args, cli_workdir, updated_at
		) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
		ON CONFLICT(id) DO UPDATE SET
			mode = excluded.mode,
			hermes_profile_id = excluded.hermes_profile_id,
			hermes_model = excluded.hermes_model,
			hermes_provider = excluded.hermes_provider,
			cli_host_id = excluded.cli_host_id,
			cli_tool = excluded.cli_tool,
			cli_binary = excluded.cli_binary,
			cli_model = excluded.cli_model,
			cli_extra_args = excluded.cli_extra_args,
			cli_workdir = excluded.cli_workdir,
			updated_at = excluded.updated_at`,
		cfg.Mode, cfg.HermesProfileID, cfg.HermesModel, cfg.HermesProvider, cfg.CLIHostID, cfg.CLITool,
		cfg.CLIBinary, cfg.CLIModel, cfg.CLIExtraArgs, cfg.CLIWorkdir, cfg.UpdatedAt,
	)
	if err != nil {
		return AIConfig{}, err
	}
	return cfg, nil
}

// cliPathBootstrap prepends common user binary directories for non-interactive SSH shells.
const cliPathBootstrap = `export PATH="$HOME/.antigravity/bin:/opt/antigravity/bin:$HOME/bin:$HOME/.local/bin:$HOME/.npm-global/bin:$HOME/.local/share/pnpm:$HOME/.bun/bin:$HOME/.cargo/bin:/usr/local/bin:/snap/bin:$PATH"; ` +
	`if [ -d "$HOME/.nvm/versions/node" ]; then _nv=$(ls -1 "$HOME/.nvm/versions/node" 2>/dev/null | sort -V | tail -n 1); [ -n "$_nv" ] && export PATH="$HOME/.nvm/versions/node/$_nv/bin:$PATH"; fi`

// resolveCLIBinary returns the effective binary name/path for cfg.
func resolveCLIBinary(cfg AIConfig) (string, error) {
	if cfg.CLIBinary != "" {
		return cfg.CLIBinary, nil
	}
	switch cfg.CLITool {
	case CLIToolAntigravity:
		return "agy", nil
	case CLIToolClaude:
		return "claude", nil
	case CLIToolCodex:
		return "codex", nil
	default:
		return "", fmt.Errorf("%w: no binary specified for tool %q", ErrInvalidAIConfig, cfg.CLITool)
	}
}

func shellPathExpr(p string) string {
	if p == "~" {
		return `"$HOME"`
	}
	if strings.HasPrefix(p, "~/") {
		return `"$HOME"/` + ShellQuote(strings.TrimPrefix(p, "~/"))
	}
	return ShellQuote(p)
}

// BuildCLICommand constructs a shell-injection-safe SSH command that reads its prompt strictly from stdin.
func BuildCLICommand(in AIConfig) (string, error) {
	return BuildCLICommandFor(in, "", "")
}

// CLI extra-args placeholders substituted by the AI model router.
const (
	CLIPlaceholderModel  = "{{model}}"
	CLIPlaceholderEffort = "{{effort}}"
)

var safeEffortRe = regexp.MustCompile(`^[a-z]{1,16}$`)

// expandCLIExtraArgs substitutes {{model}} / {{effort}} placeholders. A token whose placeholder has
// no value is dropped together with the flag token right before it (e.g. "--effort {{effort}}").
func expandCLIExtraArgs(raw, model, effort string) []string {
	out := make([]string, 0, 8)
	prevFlag := false
	for _, tok := range strings.Fields(raw) {
		hasM := strings.Contains(tok, CLIPlaceholderModel)
		hasE := strings.Contains(tok, CLIPlaceholderEffort)
		if (hasM && model == "") || (hasE && effort == "") {
			if prevFlag && !strings.Contains(tok, "=") {
				out = out[:len(out)-1]
			}
			prevFlag = false
			continue
		}
		tok = strings.ReplaceAll(tok, CLIPlaceholderModel, model)
		tok = strings.ReplaceAll(tok, CLIPlaceholderEffort, effort)
		out = append(out, tok)
		prevFlag = strings.HasPrefix(tok, "-") && !strings.Contains(tok, "=")
	}
	return out
}

// BuildCLICommandFor builds the CLI command with an optional router model/effort override.
// model replaces cfg.CLIModel; effort is passed as the tool's reasoning flag (antigravity/custom:
// --effort <level>; codex: -c model_reasoning_effort=<level>; claude: placeholder only). When
// CLIExtraArgs contains {{model}} or {{effort}} the placeholders are used instead of the default flags.
func BuildCLICommandFor(in AIConfig, model, effort string) (string, error) {
	cfg, err := ValidateAIConfig(in)
	if err != nil {
		return "", err
	}
	if model = strings.TrimSpace(model); model != "" {
		if !safeModelRe.MatchString(model) {
			return "", fmt.Errorf("%w: invalid router model", ErrInvalidAIConfig)
		}
		cfg.CLIModel = model
	}
	if effort = strings.ToLower(strings.TrimSpace(effort)); effort != "" && !safeEffortRe.MatchString(effort) {
		return "", fmt.Errorf("%w: invalid router effort", ErrInvalidAIConfig)
	}
	modelPH := strings.Contains(cfg.CLIExtraArgs, CLIPlaceholderModel)
	effortPH := strings.Contains(cfg.CLIExtraArgs, CLIPlaceholderEffort)
	bin, err := resolveCLIBinary(cfg)
	if err != nil {
		return "", err
	}

	var parts []string
	parts = append(parts, cliPathBootstrap)
	if cfg.CLIWorkdir != "" {
		parts = append(parts, "cd -- "+shellPathExpr(cfg.CLIWorkdir))
	}

	var args []string
	if cfg.CLITool == CLIToolAntigravity && cfg.CLIBinary == "" {
		// Prefer `agy` (standard Antigravity CLI launcher) and fall back to `antigravity`.
		parts = append(parts, `_agy=$(command -v agy 2>/dev/null || command -v antigravity 2>/dev/null || echo agy)`)
		args = append(args, `"$_agy"`)
	} else {
		args = append(args, shellPathExpr(bin))
	}

	switch cfg.CLITool {
	case CLIToolClaude:
		args = append(args, "'-p'", "'--output-format'", "'text'")
		if cfg.CLIModel != "" && !modelPH {
			args = append(args, "'--model'", ShellQuote(cfg.CLIModel))
		}
	case CLIToolCodex:
		args = append(args, "'exec'", "'--skip-git-repo-check'", "'--sandbox'", "'read-only'")
		if cfg.CLIModel != "" && !modelPH {
			args = append(args, "'-m'", ShellQuote(cfg.CLIModel))
		}
		if effort != "" && !effortPH {
			args = append(args, "'-c'", ShellQuote("model_reasoning_effort="+effort))
		}
	case CLIToolAntigravity, CLIToolCustom:
		if cfg.CLIModel != "" && !modelPH {
			args = append(args, "'--model'", ShellQuote(cfg.CLIModel))
		}
		if effort != "" && !effortPH {
			args = append(args, "'--effort'", ShellQuote(effort))
		}
	}

	extraTokens := expandCLIExtraArgs(cfg.CLIExtraArgs, cfg.CLIModel, effort)
	for _, tok := range extraTokens {
		args = append(args, ShellQuote(tok))
	}
	if cfg.CLITool == CLIToolClaude {
		if !slices.ContainsFunc(extraTokens, func(tok string) bool {
			return tok == "--max-turns" || strings.HasPrefix(tok, "--max-turns=")
		}) {
			args = append(args, "'--max-turns'", "'1'")
		}
		if !slices.ContainsFunc(extraTokens, func(tok string) bool {
			return tok == "--tools" || strings.HasPrefix(tok, "--tools=")
		}) {
			args = append(args, "'--tools'", "''")
		}
	}
	if cfg.CLITool == CLIToolAntigravity &&
		!slices.Contains(extraTokens, "-p") &&
		!slices.Contains(extraTokens, "--prompt") {
		baseExec := strings.Join(args, " ")
		parts = append(parts,
			`_pf=$(mktemp)`,
			`cat > "$_pf"`,
			`_plen=$(wc -c < "$_pf")`,
			fmt.Sprintf(
				`if [ "${_plen:-0}" -le 102400 ]; then _prompt=$(cat "$_pf"); rm -f "$_pf"; exec %s '-p' "$_prompt"; else trap 'rm -f "$_pf"' EXIT INT TERM; %s '-p' "Read and follow all instructions in $_pf" < "$_pf"; fi`,
				baseExec, baseExec,
			),
		)
		return strings.Join(parts, " && "), nil
	}
	if cfg.CLITool == CLIToolCodex {
		args = append(args, "'-'")
	}

	parts = append(parts, "exec "+strings.Join(args, " "))
	return strings.Join(parts, " && "), nil
}

// BuildCLIProbeCommand builds a read-only SSH probe script detecting installed AI CLI binaries.
func BuildCLIProbeCommand(customBinary string) string {
	var checks []struct{ tool, bin string }
	checks = append(checks,
		struct{ tool, bin string }{CLIToolAntigravity, "agy"},
		struct{ tool, bin string }{CLIToolAntigravity, "antigravity"},
		struct{ tool, bin string }{CLIToolClaude, "claude"},
		struct{ tool, bin string }{CLIToolCodex, "codex"},
	)
	cb := strings.TrimSpace(customBinary)
	if cb != "" && safeBinaryRe.MatchString(cb) && !strings.Contains(cb, "..") {
		dup := false
		for _, c := range checks {
			if c.bin == cb {
				dup = true
				break
			}
		}
		if !dup {
			checks = append(checks, struct{ tool, bin string }{CLIToolCustom, cb})
		}
	}

	var b strings.Builder
	b.WriteString(cliPathBootstrap)
	b.WriteString("; ")
	for _, c := range checks {
		fmt.Fprintf(&b,
			`p=$(command -v %s 2>/dev/null || true); if [ -n "$p" ]; then v=$("$p" --version 2>/dev/null | head -n 1 | tr '\r\n' ' '); printf 'CLI|%s|%s|1|%s|%s\n' "$p" "$v"; else printf 'CLI|%s|%s|0||\n'; fi; `,
			shellPathExpr(c.bin), c.tool, c.bin, "%s", "%s", c.tool, c.bin,
		)
	}
	return b.String()
}

// ParseCLIProbeOutput parses lines emitted by BuildCLIProbeCommand.
func ParseCLIProbeOutput(output string) []DetectedCLI {
	out := make([]DetectedCLI, 0, 4)
	for _, rawLine := range strings.Split(output, "\n") {
		line := strings.TrimSpace(StripANSI(rawLine))
		if !strings.HasPrefix(line, "CLI|") {
			continue
		}
		parts := strings.SplitN(line, "|", 6)
		if len(parts) < 6 {
			continue
		}
		out = append(out, DetectedCLI{
			Tool:    parts[1],
			Binary:  parts[2],
			Found:   parts[3] == "1",
			Path:    strings.TrimSpace(parts[4]),
			Version: strings.TrimSpace(parts[5]),
		})
	}
	return out
}

// BuildCLIPrompt formats system instructions and conversation history into a single stdin prompt.
func BuildCLIPrompt(systemPrompt string, messages []AIMessage) string {
	var b strings.Builder
	if sp := strings.TrimSpace(systemPrompt); sp != "" {
		b.WriteString("=== SYSTEM INSTRUCTIONS & LIVE NYXHOLM TRADING CONTEXT ===\n")
		b.WriteString(sp)
		b.WriteString("\n\n")
	}
	if len(messages) > 1 {
		b.WriteString("=== RECENT CONVERSATION ===\n")
		for _, m := range messages[:len(messages)-1] {
			role := strings.ToUpper(strings.TrimSpace(m.Role))
			if role == "" {
				role = "USER"
			}
			b.WriteString(role)
			b.WriteString(": ")
			b.WriteString(strings.TrimSpace(m.Content))
			b.WriteString("\n\n")
		}
	}
	if len(messages) > 0 {
		last := messages[len(messages)-1]
		b.WriteString("=== CURRENT REQUEST ===\n")
		b.WriteString(strings.TrimSpace(last.Content))
		b.WriteString("\n")
	}
	return b.String()
}

// StripANSI removes terminal escape sequences from CLI output.
func StripANSI(s string) string {
	if !strings.Contains(s, "\x1b") {
		return s
	}
	return ansiEscapeRe.ReplaceAllString(s, "")
}
