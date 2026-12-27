package auth

import (
	"context"
	"errors"
	"net/http"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

// Level says who may call a route. The zero value admits nobody, so a route without a rule is closed.
type Level int

const (
	Nobody Level = iota
	Public       // guests too
	Member       // every signed-in user
	Admin
)

// Rule is the access rule of one route. Engine marks routes that read or change the caller's trading engine.
type Rule struct {
	Level  Level
	Engine bool
}

// operations holds the rule of every operation in api/openapi.yaml, by generated name.
var operations = map[string]Rule{
	"Login":               {Level: Public},
	"RefreshSession":      {Level: Public}, // authenticated by the refresh cookie
	"Register":            {Level: Public},
	"RequestPasswordCode": {Level: Public},
	"ResetPassword":       {Level: Public}, // authenticated by the code

	"Logout":            {Level: Member},
	"ListSessions":      {Level: Member},
	"RevokeAllSessions": {Level: Member},
	"RevokeSession":     {Level: Member},
	"ChangePassword":    {Level: Member},
	"ChangePhone":       {Level: Member},

	"ListUsers":         {Level: Admin},
	"CreateUser":        {Level: Admin},
	"UpdateUser":        {Level: Admin},
	"ResetUserPassword": {Level: Admin},
	"ListAudit":         {Level: Admin},
	"GetSystemStatus":   {Level: Admin},

	"GetTradingStatus":         {Level: Member, Engine: true},
	"GetTradingAccount":        {Level: Member, Engine: true},
	"GetTradingCandles":        {Level: Member, Engine: true},
	"ListTradingPositions":     {Level: Member, Engine: true},
	"OpenTradingPosition":      {Level: Member, Engine: true},
	"CloseTradingPosition":     {Level: Member, Engine: true},
	"ListTradingOrders":        {Level: Member, Engine: true},
	"PlaceTradingOrder":        {Level: Member, Engine: true},
	"ModifyTradingOrder":       {Level: Member, Engine: true},
	"CancelTradingOrder":       {Level: Member, Engine: true},
	"ListTradingHistory":       {Level: Member, Engine: true},
	"GetTradingRiskLimits":     {Level: Member, Engine: true},
	"UpdateTradingRiskLimits":  {Level: Member, Engine: true},
	"TriggerTradingKillSwitch": {Level: Member, Engine: true},
	"CreateTradingWsTicket":    {Level: Member, Engine: true},
}

// OperationRule returns the rule of a generated operation name.
func OperationRule(op string) Rule { return operations[op] }

// authorize signs the caller in from the bearer token and applies rule.
func (s *Service) authorize(r *http.Request, rule Rule) (Principal, error) {
	var p Principal
	if tok := bearer(r); tok != "" && rule.Level != Public {
		var err error
		if p, err = s.Sessions.Authenticate(r.Context(), tok); err != nil && !errors.Is(err, ErrToken) && !errors.Is(err, ErrNoSession) {
			return p, err
		}
	}
	switch {
	case rule.Level == Public:
		return p, nil
	case p.User == nil:
		return p, problem.ErrUnauthenticated
	case rule.Level == Member, rule.Level == Admin && p.IsAdmin():
	default:
		return p, problem.ErrForbidden
	}
	if rule.Engine {
		if ok, err := s.HasEngine(r.Context(), p.User); err != nil {
			return p, err
		} else if !ok {
			return p, problem.ErrNoAccount
		}
	}
	return p, nil
}

// OperationGate is the strict-handler middleware that applies the rule of each operation.
func (s *Service) OperationGate(f api.StrictHandlerFunc, operationID string) api.StrictHandlerFunc {
	rule := operations[operationID]
	return func(ctx context.Context, w http.ResponseWriter, r *http.Request, request interface{}) (interface{}, error) {
		p, err := s.authorize(r, rule)
		if err != nil {
			return nil, err
		}
		return f(WithPrincipal(ctx, p), w, r, request)
	}
}

// Gate applies the rule picked for each request to a plain handler outside the OpenAPI router.
func (s *Service) Gate(rule func(*http.Request) Rule, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		p, err := s.authorize(r, rule(r))
		if err != nil {
			problem.Respond(s.Log)(w, r, err)
			return
		}
		next.ServeHTTP(w, r.WithContext(WithPrincipal(r.Context(), p)))
	})
}

// requireSession returns the caller or ErrUnauthenticated.
func requireSession(ctx context.Context) (Principal, error) {
	p, ok := PrincipalFrom(ctx)
	if !ok || p.Session == nil {
		return Principal{}, problem.ErrUnauthenticated
	}
	return p, nil
}
