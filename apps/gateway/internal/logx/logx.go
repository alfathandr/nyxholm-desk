// Package logx provides structured logging with automatic redaction of secrets
// (blueprint §10.2 A09: secrets never enter logs).
package logx

import (
	"context"
	"io"
	"log/slog"
	"regexp"
	"strings"
)

const redacted = "[REDACTED]"

// sensitiveKey matches attribute keys whose values must never be logged.
var sensitiveKey = regexp.MustCompile(`(?i)(pass(word|phrase)?|secret|token|authorization|cookie|api[-_]?key|private|kek|dek|credential|session[-_]?id|refresh|bearer|signature|recovery|master|otp|totp|seed)`)

// sensitiveValue matches secret-looking values even under innocent keys.
var sensitiveValue = []*regexp.Regexp{
	regexp.MustCompile(`eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*`),                        // JWT
	regexp.MustCompile(`(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}`),                                            // bearer header
	regexp.MustCompile(`-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(-----END [A-Z ]*PRIVATE KEY-----|$)`), // PEM private key
	regexp.MustCompile(`otpauth(-migration)?://\S+`),                                                     // TOTP URI
	regexp.MustCompile(`ya29\.[A-Za-z0-9_-]{20,}`),                                                       // Google access token
	regexp.MustCompile(`1//[A-Za-z0-9_-]{20,}`),                                                          // Google refresh token
	regexp.MustCompile(`gh[pousr]_[A-Za-z0-9]{20,}`),                                                     // GitHub token
}

// Redact returns s with secret-looking substrings replaced.
func Redact(s string) string {
	for _, re := range sensitiveValue {
		s = re.ReplaceAllString(s, redacted)
	}
	return s
}

func redactAttr(groups []string, a slog.Attr) slog.Attr {
	if a.Key == slog.TimeKey || a.Key == slog.LevelKey {
		return a
	}
	if sensitiveKey.MatchString(a.Key) {
		return slog.String(a.Key, redacted)
	}
	switch a.Value.Kind() {
	case slog.KindString:
		a.Value = slog.StringValue(Redact(a.Value.String()))
	case slog.KindAny:
		if err, ok := a.Value.Any().(error); ok {
			a.Value = slog.StringValue(Redact(err.Error()))
		} else if s, ok := a.Value.Any().(interface{ String() string }); ok {
			a.Value = slog.StringValue(Redact(s.String()))
		}
	case slog.KindGroup:
		attrs := a.Value.Group()
		out := make([]slog.Attr, len(attrs))
		for i, g := range attrs {
			out[i] = redactAttr(append(groups, a.Key), g)
		}
		a.Value = slog.GroupValue(out...)
	}
	return a
}

// New returns a JSON logger that redacts secrets in keys, values and messages.
func New(w io.Writer, level slog.Level) *slog.Logger {
	h := slog.NewJSONHandler(w, &slog.HandlerOptions{Level: level, ReplaceAttr: redactAttr})
	return slog.New(&msgRedactor{h})
}

// msgRedactor also scrubs the log message itself.
type msgRedactor struct{ slog.Handler }

func (m *msgRedactor) Handle(ctx context.Context, r slog.Record) error {
	r.Message = Redact(r.Message)
	return m.Handler.Handle(ctx, r)
}
func (m *msgRedactor) WithAttrs(a []slog.Attr) slog.Handler {
	return &msgRedactor{m.Handler.WithAttrs(a)}
}
func (m *msgRedactor) WithGroup(n string) slog.Handler { return &msgRedactor{m.Handler.WithGroup(n)} }

// SafeKey reports whether key would be redacted (used by tests and audit).
func SafeKey(key string) bool { return !sensitiveKey.MatchString(strings.TrimSpace(key)) }
