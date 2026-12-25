package logx

import (
	"bytes"
	"errors"
	"log/slog"
	"strings"
	"testing"
)

func logOnce(t *testing.T, fn func(*slog.Logger)) string {
	t.Helper()
	var buf bytes.Buffer
	fn(New(&buf, slog.LevelDebug))
	return buf.String()
}

func TestRedactsSensitiveKeys(t *testing.T) {
	out := logOnce(t, func(l *slog.Logger) {
		l.Info("login", "password", "hunter2", "refresh_token", "r-abc", "Authorization", "Bearer abcdefghij", "user", "alfath")
	})
	for _, leak := range []string{"hunter2", "r-abc", "abcdefghij"} {
		if strings.Contains(out, leak) {
			t.Fatalf("leaked %q in %s", leak, out)
		}
	}
	if !strings.Contains(out, "alfath") {
		t.Fatal("non-sensitive value must be kept")
	}
}

func TestRedactsSecretLookingValuesAndMessages(t *testing.T) {
	jwt := "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123"
	out := logOnce(t, func(l *slog.Logger) {
		l.Error("failed with "+jwt, "detail", "oops ya29.A0ARrdaM-aaaaaaaaaaaaaaaaaaaa", "err", errors.New("token 1//0gAAAAAAAAAAAAAAAAAAAAAAAA bad"))
	})
	for _, leak := range []string{jwt, "ya29.A0ARrdaM", "1//0gAAAA"} {
		if strings.Contains(out, leak) {
			t.Fatalf("leaked %q in %s", leak, out)
		}
	}
}

func TestRedactsPEMAndOtpauthAndGroups(t *testing.T) {
	pem := "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----"
	out := logOnce(t, func(l *slog.Logger) {
		l.Info("x", "blob", pem, "uri", "otpauth://totp/a?secret=ABC", slog.Group("req", slog.String("cookie", "sid=1"), slog.String("path", "/v1/x")))
	})
	for _, leak := range []string{"OPENSSH PRIVATE", "secret=ABC", "sid=1"} {
		if strings.Contains(out, leak) {
			t.Fatalf("leaked %q in %s", leak, out)
		}
	}
	if !strings.Contains(out, "/v1/x") {
		t.Fatal("path should remain")
	}
}

func TestSafeKey(t *testing.T) {
	if SafeKey("password") || SafeKey("X-Api-Key") || !SafeKey("path") {
		t.Fatal("SafeKey misclassified")
	}
}
