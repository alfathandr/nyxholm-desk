package auth

import (
	"context"
	"net/http"
	"strings"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

// Keys are the generated operation names (PascalCase), as passed to the strict middleware.
// publicOps are reachable without a Nyxholm session (they still require Cloudflare Access).
// Everything else is deny-by-default (blueprint §10.2 A01).
var publicOps = map[string]bool{
	"GetAuthStatus":             true,
	"BeginPasskeyRegistration":  true, // policy enforced in handler: first passkey only, otherwise session + step-up
	"FinishPasskeyRegistration": true,
	"BeginPasskeyLogin":         true,
	"FinishPasskeyLogin":        true,
	"RefreshSession":            true,
	"GoogleOAuthCallback":       true, // browser redirect; bound to a server-side state value
}

// stepUpOps additionally require a valid X-StepUp token bound to the session.
var stepUpOps = map[string]bool{
	"DeletePasskey":         true,
	"DisconnectIntegration": true,
	"RegisterEscrowKey":     true,
	"RestoreIntegrations":   true,
	"PutMonitorHost":        true, // stores SSH credentials on the server
	"CreateForward":         true, // stores SSH credentials on the server
	"RunServiceAction":      true, // MON-05
	"RunContainerAction":    true,
	"InstallSshKey":         true, // writes to a remote authorized_keys
	"CreateAiProvider":      true, // stores an API key on the server
	"UpdateAiProvider":      true,
	"StartRunbook":          true, // RUN-03
	"PutRevenueConnection":  true, // stores a Midtrans key on the server
	"GetSshRecording":       true, // recordings can contain secrets typed or printed in the terminal
}

// These operations require a fresh passkey proof in every browser session.
var passkeyStepUpOps = map[string]bool{
	"DeletePasskey":       true,
	"RegisterEscrowKey":   true,
	"RestoreIntegrations": true,
	"GetSshRecording":     true,
}

// IsPublic reports whether an operation is open to non-session callers. It accepts the spec operationId
// (camelCase) or the generated name (PascalCase).
func IsPublic(op string) bool {
	if op == "" {
		return false
	}
	return publicOps[strings.ToUpper(op[:1])+op[1:]]
}

// AccessGate validates the Cloudflare Access JWT on every request, even though Access also guards the edge.
func (s *Service) AccessGate(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if s.Cfg.AccessDisabled { // localhost dev/e2e only; rejected by config elsewhere
			next.ServeHTTP(w, r.WithContext(WithPrincipal(r.Context(), Principal{Email: s.Cfg.AllowedEmail})))
			return
		}
		email, err := s.Access.Verify(r.Context(), r.Header.Get("Cf-Access-Jwt-Assertion"))
		if err != nil {
			problem.Write(w, r, http.StatusUnauthorized, problem.CodeUnauthenticated, "Authentication required")
			return
		}
		next.ServeHTTP(w, r.WithContext(WithPrincipal(r.Context(), Principal{Email: email})))
	})
}

// OperationGate is the strict-handler middleware that enforces session and step-up per operation.
func (s *Service) OperationGate(f api.StrictHandlerFunc, operationID string) api.StrictHandlerFunc {
	return func(ctx context.Context, w http.ResponseWriter, r *http.Request, request interface{}) (interface{}, error) {
		p, _ := PrincipalFrom(ctx)
		if tok := bearer(r); tok != "" {
			if sess, err := s.Sessions.Authenticate(ctx, tok); err == nil {
				p.Session = sess
				ctx = WithPrincipal(ctx, p)
			} else if !publicOps[operationID] {
				return nil, problem.ErrUnauthenticated
			}
		}
		if !publicOps[operationID] && p.Session == nil {
			return nil, problem.ErrUnauthenticated
		}
		if stepUpOps[operationID] {
			verify := s.RequireOperationStepUp
			if passkeyStepUpOps[operationID] {
				verify = s.RequireStepUp
			}
			if err := verify(ctx, r); err != nil {
				return nil, err
			}
		}
		return f(ctx, w, r, request)
	}
}

// requireSession returns the caller's session or ErrUnauthenticated.
func requireSession(ctx context.Context) (Principal, error) {
	p, ok := PrincipalFrom(ctx)
	if !ok || p.Session == nil {
		return Principal{}, problem.ErrUnauthenticated
	}
	return p, nil
}

// RequireStepUp requires a passkey-backed token for security and secret access.
func (s *Service) RequireStepUp(ctx context.Context, r *http.Request) error {
	return checkStepUp(ctx, r, s.Tokens.VerifyStepUp)
}

// RequireOperationStepUp also accepts a short-lived token for the signed-in browser.
func (s *Service) RequireOperationStepUp(ctx context.Context, r *http.Request) error {
	return checkStepUp(ctx, r, s.Tokens.VerifyOperationStepUp)
}

func checkStepUp(ctx context.Context, r *http.Request, verify func(raw, sessionID string) error) error {
	p, err := requireSession(ctx)
	if err != nil {
		return err
	}
	if err := verify(r.Header.Get("X-StepUp"), p.Session.ID); err != nil {
		return problem.ErrStepUp
	}
	return nil
}

// IssueTrustedStepUp returns an existing X-StepUp header or mints an operational step-up token
// bound to the caller's verified browser session cookie (matching BeginStepUp allowTrusted=true).
// Passkey-only operations still reject operational tokens.
func (s *Service) IssueTrustedStepUp(ctx context.Context, r *http.Request) string {
	if existing := strings.TrimSpace(r.Header.Get("X-StepUp")); existing != "" {
		return existing
	}
	p, err := requireSession(ctx)
	if err != nil || s.Sessions == nil || s.Tokens == nil {
		return ""
	}
	cookie, err := r.Cookie(refreshCookie)
	if err != nil || cookie == nil || strings.TrimSpace(cookie.Value) == "" {
		return ""
	}
	until := s.Sessions.BrowserSessionUntil(p.Session, cookie.Value)
	if until.IsZero() {
		return ""
	}
	tok, _, err := s.Tokens.IssueOperationStepUp(p.Session.ID, until)
	if err != nil {
		return ""
	}
	return tok
}

// SessionGate requires a valid Nyxholm session (bearer access token) for plain http.Handlers outside the OpenAPI router,
// e.g. the AI event stream. It does not do step-up.
func (s *Service) SessionGate(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		tok := bearer(r)
		if tok == "" {
			problem.Write(w, r, http.StatusUnauthorized, problem.CodeUnauthenticated, "Authentication required")
			return
		}
		sess, err := s.Sessions.Authenticate(r.Context(), tok)
		if err != nil {
			problem.Write(w, r, http.StatusUnauthorized, problem.CodeUnauthenticated, "Authentication required")
			return
		}
		p, _ := PrincipalFrom(r.Context())
		p.Session = sess
		next.ServeHTTP(w, r.WithContext(WithPrincipal(r.Context(), p)))
	})
}
