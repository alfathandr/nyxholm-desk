package server

import (
	"sync"
	"testing"

	"github.com/getkin/kin-openapi/openapi3"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
)

func apiSwagger() (*openapi3.T, error) { return api.GetSpec() }

// The complete list of operations that may be called without a Nyxholm session. Adding to this list is a
// deliberate security decision and must be reviewed.
var publicOpsForTest = []string{
	"getAuthStatus", "beginPasskeyRegistration", "finishPasskeyRegistration", "beginPasskeyLogin",
	"finishPasskeyLogin", "refreshSession", "googleOAuthCallback",
}

var (
	once sync.Once
	g    *harness
)

func globalHarness(t *testing.T) *harness {
	once.Do(func() { g = newHarness(t, true) })
	return g
}
