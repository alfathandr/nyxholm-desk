// Package cffake is an in-memory Cloudflare API v4 (the subset Nyxholm uses) for tests and the e2e server.
package cffake

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"regexp"
	"sort"
	"strings"
	"sync"
)

// Server is the fake. Token is the only accepted bearer token.
type Server struct {
	Token string
	URL   string
	srv   *httptest.Server

	mu       sync.Mutex
	Reqs     []string
	Account  string
	Zones    map[string]map[string]any    // id -> zone
	Settings map[string]map[string]string // zone -> setting -> value
	DNS      map[string][]map[string]any  // zone -> records
	Buckets  []map[string]any
	Cors     map[string]json.RawMessage
	Tunnels  []map[string]any
	Packs    map[string][]map[string]any // zone -> certificate packs
	Rules    map[string][]map[string]any // zone -> email routing rules
	Purged   []string
	// Lifecycle, custom domains, r2.dev, catch-all and page rules (hardening D).
	Lifecycle map[string]json.RawMessage
	Domains   map[string][]string
	Managed   map[string]bool
	CatchAll  map[string]map[string]any
	PageRules map[string][]map[string]any
}

func rid() string {
	b := make([]byte, 16)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

// New starts the fake with one account, two zones, a few records, one bucket and one tunnel.
func New(token string) *Server {
	s := &Server{Token: token}
	s.seed()
	s.srv = httptest.NewServer(http.HandlerFunc(s.serve))
	s.URL = s.srv.URL + "/client/v4"
	return s
}

// Reset restores the initial data (e2e: a new world per test).
func (s *Server) Reset() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.seed()
}

func (s *Server) seed() {
	s.Reqs, s.Purged = nil, nil
	s.Account = rid()
	s.Zones, s.Settings, s.DNS = map[string]map[string]any{}, map[string]map[string]string{}, map[string][]map[string]any{}
	s.Lifecycle, s.Domains, s.Managed = map[string]json.RawMessage{}, map[string][]string{}, map[string]bool{}
	s.CatchAll, s.PageRules = map[string]map[string]any{}, map[string][]map[string]any{}
	s.Cors, s.Packs, s.Rules = map[string]json.RawMessage{}, map[string][]map[string]any{}, map[string][]map[string]any{}
	for _, n := range []string{"example.com", "alfath.id"} {
		z := rid()
		s.Zones[z] = map[string]any{"id": z, "name": n, "status": "active", "plan": map[string]any{"name": "Free Website"}, "name_servers": []string{"ada.ns.cloudflare.com", "bob.ns.cloudflare.com"}, "account": map[string]any{"id": s.Account}}
		s.Settings[z] = map[string]string{"ssl": "full", "always_use_https": "on", "min_tls_version": "1.2", "development_mode": "off"}
		s.DNS[z] = []map[string]any{
			{"id": rid(), "type": "A", "name": n, "content": "203.0.113.10", "proxied": true, "ttl": 1, "comment": "root"},
			{"id": rid(), "type": "CNAME", "name": "www." + n, "content": n, "proxied": true, "ttl": 1},
		}
		s.Packs[z] = []map[string]any{{"id": rid(), "status": "active", "type": "universal"}}
	}
	s.Buckets = []map[string]any{{"name": "assets", "creation_date": "2026-01-01T00:00:00Z", "location": "apac"}}
	s.Tunnels = []map[string]any{{"id": rid(), "name": "home", "status": "healthy", "created_at": "2026-01-01T00:00:00Z", "connections": []any{map[string]any{"colo_name": "SIN"}}}}
}

// Close stops the server.
func (s *Server) Close() { s.srv.Close() }

// ZoneID returns the id of the named zone.
func (s *Server) ZoneID(name string) string {
	s.mu.Lock()
	defer s.mu.Unlock()
	for id, z := range s.Zones {
		if z["name"] == name {
			return id
		}
	}
	return ""
}

// SetTunnelStatus changes the first tunnel's status (healthy|down).
func (s *Server) SetTunnelStatus(st string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.Tunnels[0]["status"] = st
}

// SetPackStatus changes the first zone's certificate pack status.
func (s *Server) SetPackStatus(zone, st string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.Packs[zone][0]["status"] = st
}

// Requests returns a copy of the recorded "METHOD path" lines.
func (s *Server) Requests() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]string(nil), s.Reqs...)
}

// writeRaw answers like the GraphQL endpoint: the body is the GraphQL response itself, not the REST envelope.
func writeRaw(w http.ResponseWriter, v any) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(v)
}

func write(w http.ResponseWriter, code int, result any, info any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	m := map[string]any{"success": code < 400, "errors": []any{}, "messages": []any{}, "result": result}
	if code >= 400 {
		m["errors"] = []map[string]any{{"code": code * 10, "message": http.StatusText(code)}}
		m["result"] = nil
	}
	if info != nil {
		m["result_info"] = info
	}
	_ = json.NewEncoder(w).Encode(m)
}

var (
	reZone   = regexp.MustCompile(`^/client/v4/zones/([a-f0-9]{32})(/.*)?$`)
	reAcct   = regexp.MustCompile(`^/client/v4/accounts/([a-f0-9]{32})/(.*)$`)
	reRecord = regexp.MustCompile(`^/dns_records/([a-f0-9]{32})$`)
)

func (s *Server) serve(w http.ResponseWriter, r *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.Reqs = append(s.Reqs, r.Method+" "+strings.TrimPrefix(r.URL.Path, "/client/v4"))
	if r.Header.Get("Authorization") != "Bearer "+s.Token {
		write(w, 403, nil, nil)
		return
	}
	body, _ := io.ReadAll(io.LimitReader(r.Body, 1<<20))
	var in map[string]any
	_ = json.Unmarshal(body, &in)
	p := r.URL.Path
	switch {
	case p == "/client/v4/user/tokens/verify":
		write(w, 200, map[string]any{"id": "tok", "status": "active"}, nil)
	case p == "/client/v4/accounts":
		write(w, 200, []map[string]any{{"id": s.Account, "name": "Alfath"}}, nil)
	case p == "/client/v4/graphql":
		writeRaw(w, map[string]any{"data": map[string]any{"viewer": map[string]any{"zones": []map[string]any{{"httpRequests1dGroups": []map[string]any{
			{"dimensions": map[string]string{"date": "2026-03-10"}, "sum": map[string]any{"requests": 1200, "bytes": 5000000, "threats": 3, "responseStatusMap": []map[string]any{{"edgeResponseStatus": 200, "requests": 1100}, {"edgeResponseStatus": 404, "requests": 100}}}},
			{"dimensions": map[string]string{"date": "2026-03-11"}, "sum": map[string]any{"requests": 800, "bytes": 3000000, "threats": 1, "responseStatusMap": []map[string]any{{"edgeResponseStatus": 200, "requests": 780}, {"edgeResponseStatus": 500, "requests": 20}}}},
		}}}}}})
	case p == "/client/v4/zones" && r.Method == "GET":
		out := []map[string]any{}
		for _, z := range s.Zones {
			out = append(out, z)
		}
		sort.Slice(out, func(i, j int) bool { return out[i]["name"].(string) < out[j]["name"].(string) })
		write(w, 200, out, map[string]any{"page": 1, "per_page": 50, "total_count": len(out), "total_pages": 1})
	case reZone.MatchString(p):
		m := reZone.FindStringSubmatch(p)
		s.zone(w, r, m[1], m[2], in, body)
	case reAcct.MatchString(p):
		m := reAcct.FindStringSubmatch(p)
		s.account(w, r, m[2], in)
	default:
		write(w, 404, nil, nil)
	}
}

func (s *Server) zone(w http.ResponseWriter, r *http.Request, zid, sub string, in map[string]any, raw []byte) {
	z, ok := s.Zones[zid]
	if !ok {
		write(w, 404, nil, nil)
		return
	}
	switch {
	case sub == "" && r.Method == "GET":
		write(w, 200, z, nil)
	case sub == "/settings" && r.Method == "GET":
		out := []map[string]any{}
		for k, v := range s.Settings[zid] {
			out = append(out, map[string]any{"id": k, "value": v})
		}
		write(w, 200, out, nil)
	case strings.HasPrefix(sub, "/settings/"):
		k := strings.TrimPrefix(sub, "/settings/")
		if r.Method == "PATCH" {
			if v, ok := in["value"].(string); ok {
				s.Settings[zid][k] = v
			}
		}
		write(w, 200, map[string]any{"id": k, "value": s.Settings[zid][k]}, nil)
	case sub == "/purge_cache" && r.Method == "POST":
		s.Purged = append(s.Purged, string(raw))
		write(w, 200, map[string]any{"id": rid()}, nil)
	case sub == "/ssl/certificate_packs":
		write(w, 200, s.Packs[zid], nil)
	case sub == "/dns_records" && r.Method == "GET":
		q := r.URL.Query()
		out := []map[string]any{}
		for _, rec := range s.DNS[zid] {
			if t := q.Get("type"); t != "" && rec["type"] != t {
				continue
			}
			if c := q.Get("content"); c != "" && !strings.Contains(strings.ToLower(rec["content"].(string)), strings.ToLower(c)) {
				continue
			}
			if n := q.Get("search"); n != "" && !strings.Contains(strings.ToLower(rec["name"].(string)), strings.ToLower(n)) {
				continue
			}
			out = append(out, rec)
		}
		write(w, 200, out, map[string]any{"page": 1, "total_count": len(out), "total_pages": 1})
	case sub == "/dns_records" && r.Method == "POST":
		rec := map[string]any{"id": rid()}
		for k, v := range in {
			rec[k] = v
		}
		s.DNS[zid] = append(s.DNS[zid], rec)
		write(w, 200, rec, nil)
	case sub == "/dns_records/export":
		w.Header().Set("Content-Type", "text/plain")
		var b strings.Builder
		for _, rec := range s.DNS[zid] {
			b.WriteString(rec["name"].(string) + ".\t1\tIN\t" + rec["type"].(string) + "\t" + rec["content"].(string) + "\n")
		}
		_, _ = w.Write([]byte(b.String()))
	case reRecord.MatchString(sub):
		id := reRecord.FindStringSubmatch(sub)[1]
		for i, rec := range s.DNS[zid] {
			if rec["id"] != id {
				continue
			}
			switch r.Method {
			case "DELETE":
				s.DNS[zid] = append(s.DNS[zid][:i], s.DNS[zid][i+1:]...)
				write(w, 200, map[string]any{"id": id}, nil)
			case "PATCH", "PUT":
				for k, v := range in {
					rec[k] = v
				}
				write(w, 200, rec, nil)
			default:
				write(w, 200, rec, nil)
			}
			return
		}
		write(w, 404, nil, nil)
	case sub == "/email/routing/rules" && r.Method == "GET":
		write(w, 200, s.Rules[zid], nil)
	case sub == "/email/routing/rules" && r.Method == "POST":
		rule := map[string]any{"tag": rid()}
		for k, v := range in {
			rule[k] = v
		}
		s.Rules[zid] = append(s.Rules[zid], rule)
		write(w, 200, rule, nil)
	case sub == "/email/routing":
		write(w, 200, map[string]any{"enabled": true, "status": "ready"}, nil)
	case sub == "/email/routing/rules/catch_all":
		if r.Method == "PUT" {
			s.CatchAll[zid] = in
		}
		if c := s.CatchAll[zid]; c != nil {
			write(w, 200, c, nil)
		} else {
			write(w, 200, map[string]any{"enabled": false, "actions": []any{map[string]any{"type": "drop"}}}, nil)
		}
	case strings.HasPrefix(sub, "/email/routing/rules/") && (r.Method == "DELETE" || r.Method == "PUT"):
		tag := strings.TrimPrefix(sub, "/email/routing/rules/")
		for i, rl := range s.Rules[zid] {
			if rl["tag"] == tag {
				if r.Method == "DELETE" {
					s.Rules[zid] = append(s.Rules[zid][:i], s.Rules[zid][i+1:]...)
				} else {
					for k, v := range in {
						rl[k] = v
					}
				}
				write(w, 200, map[string]any{"tag": tag}, nil)
				return
			}
		}
		write(w, 404, nil, nil)
	case sub == "/rulesets":
		write(w, 200, []any{}, nil)
	case sub == "/pagerules" && r.Method == "GET":
		write(w, 200, append([]map[string]any{}, s.PageRules[zid]...), nil)
	case sub == "/pagerules" && r.Method == "POST":
		rule := map[string]any{"id": rid()}
		for k, v := range in {
			rule[k] = v
		}
		s.PageRules[zid] = append(s.PageRules[zid], rule)
		write(w, 200, rule, nil)
	case strings.HasPrefix(sub, "/pagerules/"):
		id := strings.TrimPrefix(sub, "/pagerules/")
		for i, rl := range s.PageRules[zid] {
			if rl["id"] != id {
				continue
			}
			switch r.Method {
			case "DELETE":
				s.PageRules[zid] = append(s.PageRules[zid][:i], s.PageRules[zid][i+1:]...)
			case "PUT":
				for k, v := range in {
					rl[k] = v
				}
			}
			write(w, 200, rl, nil)
			return
		}
		write(w, 404, nil, nil)
	default:
		write(w, 404, nil, nil)
	}
}

func (s *Server) account(w http.ResponseWriter, r *http.Request, sub string, in map[string]any) {
	switch {
	case sub == "r2/buckets" && r.Method == "GET":
		write(w, 200, map[string]any{"buckets": s.Buckets}, nil)
	case sub == "r2/buckets" && r.Method == "POST":
		name, _ := in["name"].(string)
		s.Buckets = append(s.Buckets, map[string]any{"name": name, "creation_date": "2026-03-11T00:00:00Z"})
		write(w, 200, map[string]any{"name": name}, nil)
	case strings.HasPrefix(sub, "r2/buckets/") && r.Method == "DELETE" && strings.Count(sub, "/") == 2:
		name := strings.TrimPrefix(sub, "r2/buckets/")
		for i, b := range s.Buckets {
			if b["name"] == name {
				s.Buckets = append(s.Buckets[:i], s.Buckets[i+1:]...)
			}
		}
		write(w, 200, map[string]any{}, nil)
	case strings.HasSuffix(sub, "/cors") && strings.HasPrefix(sub, "r2/buckets/"):
		name := strings.Split(sub, "/")[2]
		if r.Method == "PUT" {
			b, _ := json.Marshal(in)
			s.Cors[name] = b
		}
		if c, ok := s.Cors[name]; ok {
			write(w, 200, json.RawMessage(c), nil)
		} else {
			write(w, 200, map[string]any{"rules": []any{}}, nil)
		}
	case strings.HasSuffix(sub, "/lifecycle") && strings.HasPrefix(sub, "r2/buckets/"):
		name := strings.Split(sub, "/")[2]
		if r.Method == "PUT" {
			b, _ := json.Marshal(in)
			s.Lifecycle[name] = b
		}
		if c, ok := s.Lifecycle[name]; ok {
			write(w, 200, json.RawMessage(c), nil)
		} else {
			write(w, 200, map[string]any{"rules": []any{}}, nil)
		}
	case strings.HasSuffix(sub, "/domains/managed") && strings.HasPrefix(sub, "r2/buckets/"):
		name := strings.Split(sub, "/")[2]
		if r.Method == "PUT" {
			s.Managed[name], _ = in["enabled"].(bool)
		}
		out := map[string]any{"enabled": s.Managed[name]}
		if s.Managed[name] {
			out["domain"] = "pub-" + name + ".r2.dev"
		}
		write(w, 200, out, nil)
	case strings.Contains(sub, "/domains/custom") && strings.HasPrefix(sub, "r2/buckets/"):
		name := strings.Split(sub, "/")[2]
		if i := strings.Index(sub, "/domains/custom/"); i >= 0 && r.Method == "DELETE" {
			dom := sub[i+len("/domains/custom/"):]
			l := s.Domains[name]
			for j, x := range l {
				if x == dom {
					s.Domains[name] = append(l[:j], l[j+1:]...)
				}
			}
			write(w, 200, map[string]any{"domain": dom}, nil)
			return
		}
		if r.Method == "POST" {
			d, _ := in["domain"].(string)
			s.Domains[name] = append(s.Domains[name], d)
			write(w, 200, map[string]any{"domain": d}, nil)
			return
		}
		out := []map[string]any{}
		for _, d := range s.Domains[name] {
			out = append(out, map[string]any{"domain": d, "enabled": true})
		}
		write(w, 200, map[string]any{"domains": out}, nil)
	case sub == "cfd_tunnel":
		write(w, 200, s.Tunnels, nil)
	case sub == "workers/scripts":
		write(w, 200, []map[string]any{{"id": "api-worker", "modified_on": "2026-03-01T00:00:00Z"}}, nil)
	case sub == "pages/projects":
		write(w, 200, []map[string]any{{"name": "landing", "subdomain": "landing.pages.dev", "latest_deployment": map[string]any{"id": "d1", "created_on": "2026-03-10T00:00:00Z", "latest_stage": map[string]any{"status": "success"}}}}, nil)
	case sub == "email/routing/addresses":
		write(w, 200, []map[string]any{{"email": "me@alfath.id", "verified": "2026-01-01"}}, nil)
	default:
		write(w, 404, nil, nil)
	}
}
