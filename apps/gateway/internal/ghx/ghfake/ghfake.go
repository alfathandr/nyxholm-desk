// Package ghfake is an in-memory GitHub REST API (the subset Nyxholm uses) for tests and the e2e gateway.
package ghfake

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Token is the personal access token the fake accepts.
const Token = /* #nosec G101 -- fake test credential */ "github_pat_e2e_0123456789abcdef0123456789"

type obj = map[string]any

// Server is the fake.
type Server struct {
	*httptest.Server
	mu    sync.Mutex
	runs  []obj
	seq   int64
	Calls []string
	// Dispatched lists workflow_dispatch requests as "repo workflow ref {inputs}".
	Dispatched []string
	Reruns     []string
}

// New returns a started fake with two repos, a successful and a failed run, a PR and a release.
func New() *Server {
	s := &Server{}
	s.Server = httptest.NewServer(http.HandlerFunc(s.handle))
	s.Reset()
	return s
}

// Reset restores the seed data.
func (s *Server) Reset() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.runs, s.Calls, s.Dispatched, s.Reruns, s.seq = nil, nil, nil, nil, 100
	s.addRun("alfathandr/site", "Deploy", "completed", "success", "main", "push")
	s.addRun("alfathandr/site", "CI", "completed", "failure", "feature/x", "pull_request")
	s.addRun("alfathandr/api", "CI", "completed", "success", "main", "push")
}

func (s *Server) addRun(repo, name, status, conclusion, branch, event string) obj {
	s.seq++
	now := time.Now().UTC()
	r := obj{"id": s.seq, "name": name, "status": status, "conclusion": conclusion, "head_branch": branch, "event": event, "repo": repo,
		"created_at": now.Add(-5 * time.Minute).Format(time.RFC3339), "updated_at": now.Format(time.RFC3339), "run_started_at": now.Add(-4 * time.Minute).Format(time.RFC3339),
		"html_url": "https://github.example/" + repo + "/actions/runs/" + strconv.FormatInt(s.seq, 10), "head_sha": "abc1234def", "workflow_id": 7}
	s.runs = append(s.runs, r)
	return r
}

// FailMain adds a failed run of `repo` on its default branch (the workflow_run payload is returned for webhook tests).
func (s *Server) FailMain(repo string) obj {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.addRun(repo, "Deploy", "completed", "failure", "main", "push")
}

// Snapshot returns call counts (tests).
func (s *Server) Snapshot() (calls []string, dispatched []string, reruns []string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]string(nil), s.Calls...), append([]string(nil), s.Dispatched...), append([]string(nil), s.Reruns...)
}

func write(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

func repoObj(full string) obj {
	lang := "TypeScript"
	if strings.HasSuffix(full, "/api") {
		lang = "Go"
	}
	return obj{"full_name": full, "name": strings.SplitN(full, "/", 2)[1], "owner": obj{"login": strings.SplitN(full, "/", 2)[0]}, "private": true, "language": lang, "default_branch": "main",
		"pushed_at": time.Now().Add(-time.Hour).UTC().Format(time.RFC3339), "html_url": "https://github.example/" + full, "description": "Demo " + full, "open_issues_count": 1}
}

func (s *Server) handle(w http.ResponseWriter, r *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if strings.HasPrefix(r.URL.Path, "/logs-download/") {
		w.Header().Set("Content-Type", "text/plain")
		_, _ = fmt.Fprint(w, "2026-03-01T10:00:00Z ##[group]Run npm test\n2026-03-01T10:00:05Z FAIL src/app.test.ts\n2026-03-01T10:00:06Z ##[error]Process completed with exit code 1.\n")
		return
	}
	s.Calls = append(s.Calls, r.Method+" "+r.URL.Path)
	if r.Header.Get("Authorization") != "Bearer "+Token {
		write(w, 401, obj{"message": "Bad credentials"})
		return
	}
	p := r.URL.Path
	q := r.URL.Query()
	switch {
	case p == "/user":
		write(w, 200, obj{"login": "alfathandr", "id": 1})
	case p == "/user/repos":
		write(w, 200, []obj{repoObj("alfathandr/site"), repoObj("alfathandr/api")})
	case strings.HasPrefix(p, "/repos/"):
		parts := strings.Split(strings.TrimPrefix(p, "/repos/"), "/")
		if len(parts) < 2 {
			write(w, 404, obj{"message": "Not Found"})
			return
		}
		full := parts[0] + "/" + parts[1]
		sub := strings.Join(parts[2:], "/")
		s.repo(w, r, full, sub, q)
	default:
		write(w, 404, obj{"message": "Not Found"})
	}
}

func (s *Server) repo(w http.ResponseWriter, r *http.Request, full, sub string, q map[string][]string) {
	get := func(k string) string {
		if v := q[k]; len(v) > 0 {
			return v[0]
		}
		return ""
	}
	findRun := func(id string) obj {
		for _, x := range s.runs {
			if fmt.Sprint(x["id"]) == id && x["repo"] == full {
				return x
			}
		}
		return nil
	}
	switch {
	case sub == "":
		write(w, 200, repoObj(full))
	case sub == "languages":
		write(w, 200, obj{"TypeScript": 1200, "CSS": 200})
	case sub == "commits":
		write(w, 200, []obj{{"sha": "abc1234def", "commit": obj{"message": "Fix deploy script", "author": obj{"name": "Alfath", "date": time.Now().Add(-time.Hour).UTC().Format(time.RFC3339)}}}})
	case strings.HasSuffix(sub, "/check-runs"):
		write(w, 200, obj{"total_count": 1, "check_runs": []obj{{"name": "build", "status": "completed", "conclusion": "success"}}})
	case strings.HasPrefix(sub, "commits/") && strings.HasSuffix(sub, "/status"):
		write(w, 200, obj{"state": "success", "total_count": 1})
	case sub == "actions/workflows":
		write(w, 200, obj{"total_count": 1, "workflows": []obj{{"id": 7, "name": "Deploy", "path": ".github/workflows/deploy.yml", "state": "active"}}})
	case strings.HasPrefix(sub, "actions/workflows/") && strings.HasSuffix(sub, "/dispatches") && r.Method == http.MethodPost:
		var in obj
		_ = json.NewDecoder(r.Body).Decode(&in)
		b, _ := json.Marshal(in)
		s.Dispatched = append(s.Dispatched, full+" "+strings.Split(sub, "/")[2]+" "+string(b))
		w.WriteHeader(204)
	case sub == "actions/runs":
		var out []obj
		for i := len(s.runs) - 1; i >= 0; i-- {
			x := s.runs[i]
			if x["repo"] != full || (get("branch") != "" && x["head_branch"] != get("branch")) {
				continue
			}
			out = append(out, x)
		}
		if n, _ := strconv.Atoi(get("per_page")); n > 0 && len(out) > n {
			out = out[:n]
		}
		if out == nil {
			out = []obj{}
		}
		write(w, 200, obj{"total_count": len(out), "workflow_runs": out})
	case strings.HasPrefix(sub, "actions/runs/"):
		parts := strings.Split(strings.TrimPrefix(sub, "actions/runs/"), "/")
		run := findRun(parts[0])
		if run == nil {
			write(w, 404, obj{"message": "Not Found"})
			return
		}
		switch {
		case len(parts) == 1:
			write(w, 200, run)
		case parts[1] == "jobs":
			write(w, 200, obj{"total_count": 1, "jobs": []obj{{"id": fmt.Sprint(run["id"]) + "1", "name": "test", "status": "completed", "conclusion": run["conclusion"], "started_at": run["run_started_at"], "completed_at": run["updated_at"], "steps": []obj{{"name": "npm test", "conclusion": run["conclusion"], "number": 1}}}}})
		case parts[1] == "rerun" || parts[1] == "rerun-failed-jobs":
			s.Reruns = append(s.Reruns, full+" "+parts[0]+" "+parts[1])
			run["status"], run["conclusion"] = "queued", nil
			w.WriteHeader(201)
		case parts[1] == "cancel":
			write(w, 202, obj{})
		}
	case strings.HasPrefix(sub, "actions/jobs/") && strings.HasSuffix(sub, "/logs"):
		http.Redirect(w, r /* #nosec G710 -- test fake redirecting to itself */, "http://"+r.Host+"/logs-download/"+strings.Split(sub, "/")[2], http.StatusFound)
	case sub == "pulls":
		write(w, 200, []obj{{"number": 12, "title": "Add pricing page", "user": obj{"login": "alfathandr"}, "head": obj{"ref": "feature/pricing", "sha": "abc1234def"}, "draft": false, "html_url": "https://github.example/" + full + "/pull/12", "requested_reviewers": []obj{{"login": "dewi"}}, "created_at": time.Now().Add(-24 * time.Hour).UTC().Format(time.RFC3339)}})
	case sub == "releases" || sub == "releases/latest":
		rel := obj{"tag_name": "v1.4.0", "name": "Version 1.4", "published_at": time.Now().Add(-48 * time.Hour).UTC().Format(time.RFC3339), "html_url": "https://github.example/" + full + "/releases/tag/v1.4.0", "prerelease": false}
		if sub == "releases" {
			write(w, 200, []obj{rel})
		} else {
			write(w, 200, rel)
		}
	default:
		write(w, 404, obj{"message": "Not Found"})
	}
}
