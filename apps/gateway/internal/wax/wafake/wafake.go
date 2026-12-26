// Package wafake is an in-memory OpenWA instance for tests. It implements only the subset Nyxholm uses: health, key check,
// sessions, and sending text.
package wafake

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
)

// Key is the API key the fake accepts.
const Key = "e2e-openwa-key"

type obj = map[string]any

// Server is the fake.
type Server struct {
	*httptest.Server
	mu   sync.Mutex
	sent map[string][]string // session|chat -> texts
}

// New returns a started fake with one connected session ("main").
func New() *Server {
	s := &Server{sent: map[string][]string{}}
	s.Server = httptest.NewServer(http.HandlerFunc(s.handle))
	return s
}

func write(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

func (s *Server) handle(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path == "/api/health" {
		write(w, 200, obj{"status": "ok", "version": "0.10.6"})
		return
	}
	if r.Header.Get("X-API-Key") != Key {
		write(w, 401, obj{"message": "invalid api key"})
		return
	}
	switch r.Method + " " + strings.TrimPrefix(r.URL.Path, "/api") {
	case "POST /auth/validate":
		write(w, 200, obj{"valid": true, "role": "operator"})
	case "GET /sessions":
		write(w, 200, []obj{{"id": "main", "name": "Studio line", "status": "ready", "phone": "6281234567890", "engineLoaded": true}})
	case "POST /sessions/main/messages":
		var in struct{ ChatID, Text string }
		if json.NewDecoder(io.LimitReader(r.Body, 1<<20)).Decode(&in) != nil {
			write(w, 400, obj{"message": "invalid body"})
			return
		}
		s.mu.Lock()
		s.sent["main|"+in.ChatID] = append(s.sent["main|"+in.ChatID], in.Text)
		s.mu.Unlock()
		write(w, 201, obj{"id": "m1"})
	default:
		write(w, 404, obj{"message": "not found"})
	}
}

// Sent returns the texts sent to a chat.
func (s *Server) Sent(session, chat string) []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]string(nil), s.sent[session+"|"+chat]...)
}
