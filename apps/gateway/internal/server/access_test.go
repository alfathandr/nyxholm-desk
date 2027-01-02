package server

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"

	"github.com/getkin/kin-openapi/openapi3"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

const someID = "00000000-0000-4000-8000-000000000000"

// who may call a route, written down a second time on purpose: a change of the rules must show up here too.
type who int

const (
	everybody   who = iota // guests too
	signedIn               // user and admin
	onEngine               // user and admin, each on an engine of their own
	needsBot               // onEngine, and the bot mm_hunter
	adminOnly              //
	adminEngine            // admin on their own engine
)

// operationAccess covers every operation of api/openapi.yaml, by generated name.
var operationAccess = map[string]struct {
	who  who
	body string
}{
	"Login":                    {everybody, `{"email":"x@example.com","password":"x"}`},
	"RefreshSession":           {everybody, ""},
	"Register":                 {everybody, `{"email":"x","name":"x","password":"x","phone":"x"}`},
	"RequestPasswordCode":      {everybody, `{"email":"x@example.com"}`},
	"ResetPassword":            {everybody, `{"email":"x@example.com","code":"1","newPassword":"x"}`},
	"Logout":                   {signedIn, ""},
	"ListSessions":             {signedIn, ""},
	"RevokeAllSessions":        {signedIn, ""},
	"RevokeSession":            {signedIn, ""},
	"ChangePassword":           {signedIn, `{"currentPassword":"x","newPassword":"x"}`},
	"ChangePhone":              {signedIn, `{"phone":"x","currentPassword":"x"}`},
	"ListUsers":                {adminOnly, ""},
	"CreateUser":               {adminOnly, `{"email":"x","name":"x","password":"x","bots":[]}`},
	"UpdateUser":               {adminOnly, `{"active":true}`},
	"ResetUserPassword":        {adminOnly, `{"password":"x"}`},
	"ListAudit":                {adminOnly, ""},
	"GetSystemStatus":          {adminOnly, ""},
	"GetTradingStatus":         {onEngine, ""},
	"GetTradingAccount":        {onEngine, ""},
	"GetTradingCandles":        {onEngine, ""},
	"ListTradingPositions":     {onEngine, ""},
	"OpenTradingPosition":      {onEngine, `{"side":"buy","volume":"0.01","stopLoss":"1"}`},
	"CloseTradingPosition":     {onEngine, ""},
	"ListTradingOrders":        {onEngine, ""},
	"PlaceTradingOrder":        {onEngine, `{"orderType":"limit","side":"buy","volume":"0.01","price":"1","stopLoss":"1"}`},
	"ModifyTradingOrder":       {onEngine, `{"stopLoss":"1"}`},
	"CancelTradingOrder":       {onEngine, ""},
	"ListTradingHistory":       {onEngine, ""},
	"GetTradingRiskLimits":     {onEngine, ""},
	"UpdateTradingRiskLimits":  {onEngine, `{"requireStopLoss":true,"maxLotPerTrade":"0.01","maxOpenPositions":2,"maxDailyLossUsd":"2.00","maxQuoteAgeMs":5000}`},
	"TriggerTradingKillSwitch": {onEngine, `{"reason":"uji"}`},
	"CreateTradingWsTicket":    {onEngine, ""},
}

// routeAccess covers the routes outside the spec: "METHOD path" by pattern.
var routeAccess = map[string]map[string]who{
	"/v1/wa/": {
		"GET /v1/wa/connection": adminOnly, "PUT /v1/wa/connection": adminOnly, "DELETE /v1/wa/connection": adminOnly,
		"POST /v1/wa/connection/test": adminOnly, "GET /v1/wa/sessions": adminOnly, "PUT /v1/wa/session": adminOnly,
	},
	"/v1/hermes/": {
		"POST /v1/hermes/test": adminOnly, "GET /v1/hermes/profiles": adminOnly, "POST /v1/hermes/profiles": adminOnly,
		"GET /v1/hermes/chat/context": adminOnly, "POST /v1/hermes/chat/stream": adminOnly,
		"GET /v1/hermes/profiles/x": adminOnly, "PUT /v1/hermes/profiles/x": adminOnly, "DELETE /v1/hermes/profiles/x": adminOnly,
		"GET /v1/hermes/profiles/x/models": adminOnly, "GET /v1/hermes/settings/defaults": adminOnly, "PATCH /v1/hermes/settings/defaults": adminOnly,
	},
	"POST /v1/trading/chat/stream": {"POST /v1/trading/chat/stream": adminEngine},
	"/v1/trading/ai/":              {"GET /v1/trading/ai/config": adminOnly, "PUT /v1/trading/ai/config": adminOnly, "POST /v1/trading/ai/test": adminOnly},
	"/v1/trading/ai-router/": {
		"GET /v1/trading/ai-router/config": adminOnly, "PUT /v1/trading/ai-router/config": adminOnly, "POST /v1/trading/ai-router/test": adminOnly,
		"GET /v1/trading/ai-router/hermes-models": adminOnly, "POST /v1/trading/ai-router/reset-quota": adminOnly,
	},
	"/v1/trading/autopilot/": {
		"GET /v1/trading/autopilot/state": adminEngine, "PUT /v1/trading/autopilot/config": adminEngine, "POST /v1/trading/autopilot/start": adminEngine,
		"POST /v1/trading/autopilot/stop": adminEngine, "POST /v1/trading/autopilot/run-now": adminEngine, "GET /v1/trading/autopilot/audit": adminEngine,
		"GET /v1/trading/autopilot/journal": adminEngine, "POST /v1/trading/autopilot/override": adminEngine,
	},
	"/v1/trading/strategies":         {"GET /v1/trading/strategies": adminEngine},
	"/v1/trading/strategies/":        {"PUT /v1/trading/strategies/general": adminEngine, "GET /v1/trading/strategies/preview": adminEngine},
	"/v1/trading/notifications/":     {"GET /v1/trading/notifications/config": signedIn, "PUT /v1/trading/notifications/config": signedIn, "POST /v1/trading/notifications/test": signedIn},
	"/v1/trading/events":             {"GET /v1/trading/events": signedIn},
	"/v1/trading/events/":            {"GET /v1/trading/events/x": signedIn},
	"/v1/trading/events/settings":    {"GET /v1/trading/events/settings": adminOnly, "PUT /v1/trading/events/settings": adminOnly},
	"/v1/trading/instrument":         {"PUT /v1/trading/instrument": onEngine},
	"/v1/trading/kill-switch/reset":  {"POST /v1/trading/kill-switch/reset": onEngine},
	"/v1/trading/indicator-settings": {"GET /v1/trading/indicator-settings": onEngine, "PUT /v1/trading/indicator-settings": onEngine},
	"/v1/trading/orderbook":          {"GET /v1/trading/orderbook": onEngine},
	"/v1/trading/performance/":       {"GET /v1/trading/performance/summary": onEngine},
	"/v1/trading/accounts":           {"GET /v1/trading/accounts": signedIn, "POST /v1/trading/accounts": signedIn},
	"/v1/trading/accounts/": {
		"PUT /v1/trading/accounts/x": signedIn, "DELETE /v1/trading/accounts/x": signedIn, "POST /v1/trading/accounts/x/activate": signedIn,
		"POST /v1/trading/accounts/x/enable": signedIn, "POST /v1/trading/accounts/x/test": signedIn,
	},
	"DELETE /v1/users/{id}":               {"DELETE /v1/users/" + someID: adminOnly},
	"POST /v1/users/{id}/bot-config/sync": {"POST /v1/users/" + someID + "/bot-config/sync": adminOnly},
	"GET /v1/users/trading":               {"GET /v1/users/trading": adminOnly},
	"GET /v1/system/health":               {"GET /v1/system/health": adminOnly},
	"/v1/users/{id}/trading/": {
		"GET /v1/users/" + someID + "/trading/account": adminOnly, "GET /v1/users/" + someID + "/trading/performance/summary": adminOnly,
		"POST /v1/users/" + someID + "/trading/positions": adminOnly,
	},
	"GET /v1/trading/fx":                                 {"GET /v1/trading/fx": signedIn},
	"/v1/public/trading/chart":                           {"GET /v1/public/trading/chart": everybody},
	"/v1/public/trading/board":                           {"GET /v1/public/trading/board": everybody},
	"/v1/trading/python-bots":                            {"GET /v1/trading/python-bots": onEngine},
	"/v1/trading/python-bots/":                           botAccess(),
	"POST /v1/trading/positions/{id}/ratchet-permission": {"POST /v1/trading/positions/1/ratchet-permission": onEngine},

	"POST /v1/trading/positions/close-many":               {"POST /v1/trading/positions/close-many": onEngine},
	"POST /v1/trading/positions/{id}/close-by":            {"POST /v1/trading/positions/1/close-by": onEngine},
	"PUT /v1/trading/positions/{id}/trailing":             {"PUT /v1/trading/positions/1/trailing": onEngine},
	"DELETE /v1/trading/positions/{id}/trailing":          {"DELETE /v1/trading/positions/1/trailing": onEngine},
	"PUT /v1/trading/positions/{id}/scale-out":            {"PUT /v1/trading/positions/1/scale-out": onEngine},
	"DELETE /v1/trading/positions/{id}/scale-out":         {"DELETE /v1/trading/positions/1/scale-out": onEngine},
	"GET /v1/trading/history/orders":                      {"GET /v1/trading/history/orders": onEngine},
	"GET /v1/trading/journal":                             {"GET /v1/trading/journal": onEngine},
	"GET /v1/trading/journal/{id}":                        {"GET /v1/trading/journal/1": onEngine},
	"PUT /v1/trading/journal/{id}":                        {"PUT /v1/trading/journal/1": onEngine},
	"PUT /v1/trading/journal/days/{day}":                  {"PUT /v1/trading/journal/days/2026-01-05": onEngine},
	"GET /v1/trading/instruments/{instrument}/conditions": {"GET /v1/trading/instruments/XAUUSD/conditions": onEngine},
	"GET /v1/trading/exness-account":                      {"GET /v1/trading/exness-account": onEngine},
	"PUT /v1/trading/exness-account/leverage":             {"PUT /v1/trading/exness-account/leverage": onEngine},
	"PUT /v1/trading/exness-account/execution-type":       {"PUT /v1/trading/exness-account/execution-type": onEngine},
	"GET /v1/trading/signal-report":                       {"GET /v1/trading/signal-report": onEngine},
	"POST /v1/trading/signal-report":                      {"POST /v1/trading/signal-report": onEngine},
	"DELETE /v1/trading/signal-report":                    {"DELETE /v1/trading/signal-report": onEngine},
	"GET /v1/trading/alarms":                              {"GET /v1/trading/alarms": onEngine},
	"POST /v1/trading/alarms":                             {"POST /v1/trading/alarms": onEngine},
	"PUT /v1/trading/alarms/margin":                       {"PUT /v1/trading/alarms/margin": onEngine},
	"PUT /v1/trading/alarms/{id}":                         {"PUT /v1/trading/alarms/1": onEngine},
	"DELETE /v1/trading/alarms/{id}":                      {"DELETE /v1/trading/alarms/1": onEngine},
	"POST /v1/trading/exness-account/deposit":             {"POST /v1/trading/exness-account/deposit": onEngine},
}

func botAccess() map[string]who {
	out := map[string]who{}
	add := func(w who, routes ...string) {
		for _, r := range routes {
			method, path, _ := strings.Cut(r, " ")
			out[method+" /v1/trading/python-bots/"+path] = w
		}
	}
	add(onEngine, "POST pause-all", "GET audit", "GET audit/summary", "GET watch-chart", "GET chart-activity", "GET capabilities",
		"GET coordination", "GET coordination/history", "GET coordination/exposure", "GET health", "GET history", "GET pause-status", "GET trades",
		"GET instruments/specs", "POST mm_hunter/backtest")
	add(needsBot, "GET mm_hunter", "PUT mm_hunter/config", "PUT mm_hunter/config/validate", "GET mm_hunter/config/schema", "GET mm_hunter/config/history",
		"POST mm_hunter/start", "POST mm_hunter/stop", "POST mm_hunter/pause", "POST mm_hunter/resume",
		"POST mm_hunter/reset-cooldown", "POST mm_hunter/reset-daily-state", "POST mm_hunter/close-positions", "POST mm_hunter/run-once",
		"POST mm_hunter/release-unknown-orders", "GET mm_hunter/health", "GET mm_hunter/effective-config",
		"GET mm_hunter/replay", "POST mm_hunter/replay", "DELETE mm_hunter/replay",
		"PUT mm_hunter/instrument", "PUT mm_hunter/instruments/XAUUSD",
		"GET mm_hunter/instrument-settings", "PUT mm_hunter/instrument-settings/XAUUSD", "DELETE mm_hunter/instrument-settings/XAUUSD",
		"GET custom", "POST custom", "GET custom/guide", "POST custom/check", "DELETE custom/custom_0a1b2c3d",
		"GET custom_0a1b2c3d", "POST custom_0a1b2c3d/start", "PUT custom_0a1b2c3d/config")
	add(adminEngine, "PUT mm_hunter/ai-autopilot", "PUT custom_0a1b2c3d/ai-autopilot", "PUT coordination", "POST reset-daily-state-all", "POST config/batch",
		"GET live-multi-instrument", "PUT live-multi-instrument", "POST resume-all")
	return out
}

type accessCase struct {
	method, path string
	body         []byte
	who          who
}

func accessCases(t *testing.T) []accessCase {
	t.Helper()
	spec, err := apiSwagger()
	if err != nil {
		t.Fatal(err)
	}
	var out []accessCase
	seen := map[string]bool{}
	for path, item := range spec.Paths.Map() {
		for method, op := range item.Operations() {
			want, ok := operationAccess[op.OperationID]
			if !ok {
				t.Errorf("%s has no entry in operationAccess", op.OperationID)
				continue
			}
			seen[op.OperationID] = true
			path := strings.NewReplacer("{id}", someID).Replace(path)
			if q := requiredQuery(op); q != "" {
				path += "?" + q
			}
			c := accessCase{method: method, path: "/v1" + path, who: want.who}
			if want.body != "" {
				c.body = []byte(want.body)
			}
			out = append(out, c)
		}
	}
	for op := range operationAccess {
		if !seen[op] {
			t.Errorf("%s is not in the spec", op)
		}
	}
	for pattern := range routeRules {
		if len(routeAccess[pattern]) == 0 {
			t.Errorf("route %s has no entry in routeAccess", pattern)
		}
	}
	for pattern, routes := range routeAccess {
		if _, ok := routeRules[pattern]; !ok {
			t.Errorf("route %s does not exist", pattern)
		}
		for route, w := range routes {
			method, path, _ := strings.Cut(route, " ")
			c := accessCase{method: method, path: path, who: w}
			if method != "GET" && method != "DELETE" {
				c.body = []byte(`{}`)
			}
			out = append(out, c)
		}
	}
	slices.SortFunc(out, func(a, b accessCase) int { return strings.Compare(a.path+a.method, b.path+b.method) })
	return out
}

func requiredQuery(op *openapi3.Operation) string {
	for _, p := range op.Parameters {
		if p.Value.In == "query" && p.Value.Required && p.Value.Name == "timeframe" {
			return "timeframe=M5"
		}
	}
	return ""
}

// spyEngine answers every request and remembers which ones reached it.
type spyEngine struct {
	*httptest.Server
	mu   sync.Mutex
	hits []string
}

func newSpyEngine(t *testing.T) *spyEngine {
	e := &spyEngine{}
	e.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		e.mu.Lock()
		e.hits = append(e.hits, r.Method+" "+r.URL.Path)
		e.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/v1/trading/python-bots" {
			_, _ = w.Write([]byte(`{"engineMode":"real","items":[{"botId":"mm_hunter","n":"1.10"},{"botId":"trend_runner"}]}`))
			return
		}
		_, _ = w.Write([]byte(`{"items":[],"mode":"real"}`))
	}))
	t.Cleanup(e.Close)
	return e
}

func (e *spyEngine) take() []string {
	e.mu.Lock()
	defer e.mu.Unlock()
	h := e.hits
	e.hits = nil
	return h
}

func code(r resp) string {
	var p struct {
		Code string `json:"code"`
	}
	_ = json.Unmarshal(r.body, &p)
	return p.Code
}

// refused reports whether an answer comes from the access rules.
func refused(r resp) bool {
	return r.status == http.StatusUnauthorized || r.status == http.StatusForbidden || code(r) == "no_exness_account"
}

// TestEveryEndpointForAdminUserAndGuest calls every route as each kind of caller.
func TestEveryEndpointForAdminUserAndGuest(t *testing.T) {
	cases := accessCases(t)
	engine := newSpyEngine(t)
	h := newTradingHarness(t, engine.URL)
	h.onboard()
	ownEngine := map[string]bool{"punya@example.com": true, "tanpa-bot@example.com": true}
	h.svc.HasEngine = func(_ context.Context, u *db.User) (bool, error) { return u.Email == email || ownEngine[u.Email], nil }

	callers := []struct {
		name string
		want func(who) (status int, code string) // 0: let through
	}{
		{"tamu", func(w who) (int, string) {
			if w == everybody {
				return 0, ""
			}
			return 401, "unauthenticated"
		}},
		{"user tanpa engine", func(w who) (int, string) {
			switch w {
			case everybody, signedIn:
				return 0, ""
			case adminOnly, adminEngine:
				return 403, "forbidden"
			}
			return 409, "no_exness_account"
		}},
		{"user dengan engine dan bot", func(w who) (int, string) {
			if w == adminOnly || w == adminEngine {
				return 403, "forbidden"
			}
			return 0, ""
		}},
		{"user dengan engine tanpa bot", func(w who) (int, string) {
			switch w {
			case adminOnly, adminEngine:
				return 403, "forbidden"
			case needsBot:
				return 403, "bot_not_allowed"
			}
			return 0, ""
		}},
		{"admin", func(who) (int, string) { return 0, "" }},
	}
	users := map[string]struct {
		mail string
		bots []string
	}{
		"user tanpa engine":            {"belum@example.com", []string{"mm_hunter", "trend_runner"}},
		"user dengan engine dan bot":   {"punya@example.com", []string{"mm_hunter", "custom"}},
		"user dengan engine tanpa bot": {"tanpa-bot@example.com", nil},
	}
	for _, u := range users {
		h.friend(u.mail, u.bots...)
	}
	calls := 0
	for _, who := range callers {
		t.Run(who.name, func(t *testing.T) {
			for _, c := range cases {
				// A fresh session every time: some of these calls end the session they are made with.
				browser, hdr := h.sibling(), map[string]string{}
				if u, ok := users[who.name]; ok {
					hdr = bearer(browser.mustLogin(u.mail, friendPassword))
				} else if who.name == "admin" {
					hdr = bearer(browser.mustLogin(email, password))
				}
				if c.path == "/v1/auth/refresh" && who.name == "tamu" {
					browser.cookie = map[string]string{}
				}
				engine.take()
				var body any
				if c.body != nil {
					body = c.body
				}
				r := browser.do(c.method, c.path, body, hdr)
				calls++
				status, want := who.want(c.who)
				switch {
				case status == 0 && refused(r) && !ownAnswer(c.path, who.name, r):
					t.Errorf("%s %s must be open: %d %s", c.method, c.path, r.status, r.body)
				case status != 0 && (r.status != status || code(r) != want):
					t.Errorf("%s %s = %d %s, want %d %s", c.method, c.path, r.status, r.body, status, want)
				}
				if hits := engine.take(); status != 0 && len(hits) > 0 {
					t.Errorf("%s %s was refused but reached the engine: %v", c.method, c.path, hits)
				}
			}
		})
	}
	t.Logf("%d routes, %d calls", len(cases), calls)
}

// ownAnswer lists answers that look like a refusal but come from the handler itself.
func ownAnswer(path, who string, r resp) bool {
	switch path {
	case "/v1/auth/login":
		return code(r) == "invalid_credentials"
	case "/v1/auth/refresh":
		return who == "tamu" && r.status == 401
	}
	return false
}

func TestUnknownRoutesAreClosed(t *testing.T) {
	if r := (auth.OperationRule("SomethingNew")); r.Level != auth.Nobody {
		t.Fatalf("an operation without a rule must be closed: %+v", r)
	}
	h := newHarness(t)
	if _, err := h.feat.guard("/v1/trading/baru", http.NotFoundHandler()); err == nil {
		t.Fatal("a route without a rule must stop the gateway")
	}
	closed := h.svc.Gate(func(*http.Request) auth.Rule { return auth.Rule{} }, http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		t.Error("reached a route nobody may call")
	}))
	req := httptest.NewRequest("GET", "/", nil)
	req.Header.Set("Authorization", "Bearer "+h.onboard())
	w := httptest.NewRecorder()
	if closed.ServeHTTP(w, req); w.Code != 403 {
		t.Fatalf("closed route: %d", w.Code)
	}
}

func TestImportedBotsNeedTheirOwnRight(t *testing.T) {
	const bot = "custom_0a1b2c3d"
	var mu sync.Mutex
	var stopped []string
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/stop") {
			mu.Lock()
			stopped = append(stopped, r.URL.Path)
			mu.Unlock()
		}
		_, _ = w.Write([]byte(`{"items":[{"botId":"mm_hunter","enabled":true},{"botId":"` + bot + `","enabled":true}]}`))
	}))
	t.Cleanup(engine.Close)
	h := newTradingHarness(t, engine.URL)
	admin := h.onboard()
	h.svc.HasEngine = func(context.Context, *db.User) (bool, error) { return true, nil }
	friend, access := h.friend("teman@example.com", "mm_hunter")
	const base = "/v1/trading/python-bots"
	for _, path := range []string{base + "/custom", base + "/custom/guide", base + "/" + bot} {
		if r := friend.do("GET", path, nil, bearer(access)); code(r) != "bot_not_allowed" {
			t.Errorf("%s without the right: %d %s", path, r.status, r.body)
		}
	}
	if r := friend.do("GET", base, nil, bearer(access)); strings.Contains(string(r.body), bot) {
		t.Errorf("a bot without the right must stay hidden: %s", r.body)
	}
	id := userID(t, h, admin, "teman@example.com")
	set := func(bots ...string) {
		if r := h.do("PATCH", "/v1/users/"+id, map[string]any{"bots": bots}, bearer(admin)); r.status != 200 {
			t.Fatalf("update: %d %s", r.status, r.body)
		}
	}
	set("mm_hunter", "custom")
	if r := friend.do("POST", base+"/"+bot+"/start", map[string]any{}, bearer(access)); r.status != 200 {
		t.Errorf("with the right: %d %s", r.status, r.body)
	}
	if r := friend.do("POST", base+"/custom", map[string]any{"text": "{}"}, bearer(access)); r.status != 200 {
		t.Errorf("import with the right: %d %s", r.status, r.body)
	}
	if r := friend.do("GET", base+"/custom_zz", nil, bearer(access)); r.status != 404 && r.status != 403 {
		t.Errorf("an id the engine never makes up: %d", r.status)
	}
	mu.Lock()
	stopped = nil
	mu.Unlock()
	set("mm_hunter")
	mu.Lock()
	defer mu.Unlock()
	if !slices.Equal(stopped, []string{base + "/" + bot + "/stop"}) {
		t.Errorf("taking the right away stops the imported bots only: %v", stopped)
	}
	// The admin reads the rules, and nothing else, of another user's bots.
	if r := h.do("GET", "/v1/users/"+id+"/trading/python-bots/custom", nil, bearer(admin)); r.status != 200 {
		t.Errorf("admin read: %d %s", r.status, r.body)
	}
	if r := h.do("DELETE", "/v1/users/"+id+"/trading/python-bots/custom/"+bot, nil, bearer(admin)); r.status != 405 {
		t.Errorf("admin write: %d", r.status)
	}
	for _, path := range []string{"journal", "journal?from=2026-01-01&bot=manual", "journal/9001"} {
		if r := h.do("GET", "/v1/users/"+id+"/trading/"+path, nil, bearer(admin)); r.status != 200 {
			t.Errorf("admin reads %s: %d %s", path, r.status, r.body)
		}
		if r := h.do("GET", "/v1/users/"+id+"/trading/"+path, nil, bearer(access)); r.status != 403 {
			t.Errorf("a user reads the %s of somebody: %d", path, r.status)
		}
	}
	for path, want := range map[string]int{"journal/9001": 405, "journal/days/2026-01-05": 405} {
		if r := h.do("PUT", "/v1/users/"+id+"/trading/"+path, map[string]any{"note": "x"}, bearer(admin)); r.status != want {
			t.Errorf("admin writes %s: %d", path, r.status)
		}
	}
	if r := h.do("GET", "/v1/users/"+id+"/trading/journal/days/2026-01-05", nil, bearer(admin)); r.status != 404 {
		t.Errorf("a journal path that does not exist: %d", r.status)
	}
}

func TestUserSeesOnlyAllowedBots(t *testing.T) {
	engine := newSpyEngine(t)
	h := newTradingHarness(t, engine.URL)
	admin := h.onboard()
	h.svc.HasEngine = func(context.Context, *db.User) (bool, error) { return true, nil }
	bots := func(b *harness, access string) []string {
		var got []string
		r := b.do("GET", "/v1/trading/python-bots", nil, bearer(access))
		for _, it := range r.json(t)["items"].([]any) {
			got = append(got, it.(map[string]any)["botId"].(string))
		}
		if !strings.Contains(string(r.body), `"engineMode":"real"`) {
			t.Errorf("the rest of the overview must stay: %s", r.body)
		}
		return got
	}
	if got := bots(h, admin); len(got) != 2 {
		t.Fatalf("admin: %v", got)
	}
	friend, access := h.friend("teman@example.com", "trend_runner")
	if got := bots(friend, access); !slices.Equal(got, []string{"trend_runner"}) {
		t.Fatalf("user: %v", got)
	}
	// Taking a bot away works at once, without a new login.
	id := userID(t, h, admin, "teman@example.com")
	if r := h.do("PATCH", "/v1/users/"+id, map[string]any{"bots": []string{}}, bearer(admin)); r.status != 200 {
		t.Fatalf("update: %d %s", r.status, r.body)
	}
	if got := bots(friend, access); len(got) != 0 {
		t.Fatalf("after revoking: %v", got)
	}
	if r := friend.do("POST", "/v1/trading/python-bots/trend_runner/start", map[string]any{}, bearer(access)); code(r) != "bot_not_allowed" {
		t.Fatalf("start after revoking: %d %s", r.status, r.body)
	}
}
