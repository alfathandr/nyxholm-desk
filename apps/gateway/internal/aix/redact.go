// Package aix is the multi-provider AI client (blueprint §7.10): Gemini, Anthropic and any OpenAI-compatible endpoint
// (9router), with ordered fallback, streaming, secret redaction before anything leaves the gateway, and a usage log.
package aix

import "regexp"

const mask = "[REDACTED]"

var redactors = []struct {
	re   *regexp.Regexp
	repl string
}{
	{regexp.MustCompile(`(?s)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|$)`), mask},
	{regexp.MustCompile(`\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\b`), mask}, // JWT
	{regexp.MustCompile(`\b(?:AKIA|ASIA)[A-Z0-9]{16}\b`), mask},                                  // AWS access key id
	{regexp.MustCompile(`\bgh[pousr]_[A-Za-z0-9]{20,}\b`), mask},                                 // GitHub tokens
	{regexp.MustCompile(`\bgithub_pat_[A-Za-z0-9_]{20,}\b`), mask},
	{regexp.MustCompile(`\bsk-[A-Za-z0-9_-]{16,}\b`), mask},                       // OpenAI/Anthropic style
	{regexp.MustCompile(`\bAIza[0-9A-Za-z_-]{30,}\b`), mask},                      // Google API key
	{regexp.MustCompile(`\bxox[baprs]-[A-Za-z0-9-]{10,}\b`), mask},                // Slack
	{regexp.MustCompile(`(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{12,}`), "${1}" + mask}, // Authorization headers
	{regexp.MustCompile(`(?i)((?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|authorization)\s*[=:]\s*)("[^"\n]*"|'[^'\n]*'|[^\s,;]+)`), "${1}" + mask},
	{regexp.MustCompile(`(?i)(://[^/\s:@]+:)[^@\s/]+(@)`), "${1}" + mask + "${2}"}, // user:pass@host
}

// Redact masks credential-shaped text (AI-05). It is deliberately aggressive: a false positive costs a word of context,
// a miss leaks a secret to a third party.
func Redact(s string) string {
	for _, r := range redactors {
		s = r.re.ReplaceAllString(s, r.repl)
	}
	return s
}
