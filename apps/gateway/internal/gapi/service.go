package gapi

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"strings"
	"sync"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/googleauth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/integrations"
)

// Errors.
var (
	ErrNotAllowed = errors.New("gapi: call is not allowed")
	ErrNoAccount  = errors.New("gapi: account not found")
	ErrReconnect  = errors.New("gapi: google authorization must be renewed")
	ErrUpstream   = errors.New("gapi: google unavailable")
	ErrTooLarge   = errors.New("gapi: body too large")
)

// DefaultBases are the production API roots.
var DefaultBases = map[string]string{
	Calendar: "https://www.googleapis.com/calendar/v3",
	Tasks:    "https://tasks.googleapis.com/tasks/v1",
	Drive:    "https://www.googleapis.com/drive/v3",
	Upload:   "https://www.googleapis.com/upload/drive/v3",
	Gmail:    "https://gmail.googleapis.com/gmail/v1",
	People:   "https://people.googleapis.com/v1",
}

// Service proxies allowlisted Google calls.
type Service struct {
	Ints  *integrations.Service
	FlowB *googleauth.Flow // project B (External) — the default
	FlowA *googleauth.Flow // project A (Workspace, Internal), optional
	Bases map[string]string

	mu      sync.Mutex
	clients map[string]*http.Client
}

// New returns a Service with production bases.
func New(ints *integrations.Service, b, a *googleauth.Flow) *Service {
	bases := map[string]string{}
	for k, v := range DefaultBases {
		bases[k] = v
	}
	return &Service{Ints: ints, FlowB: b, FlowA: a, Bases: bases, clients: map[string]*http.Client{}}
}

type account struct {
	id      string
	refresh string
	project string
}

func (s *Service) account(ctx context.Context, acct, product string) (*account, error) {
	var rec *integrations.Record
	if AccountKind(product) == "primary" {
		if acct != "primary" {
			return nil, ErrNoAccount
		}
		r, err := s.Ints.ByProvider(ctx, integrations.ProviderGoogle)
		if err != nil || r == nil {
			return nil, ErrNoAccount
		}
		rec = r
	} else {
		all, err := s.Ints.List(ctx)
		if err != nil {
			return nil, err
		}
		for i := range all {
			if all[i].ID == acct && all[i].Provider == integrations.ProviderGmail {
				rec = &all[i]
			}
		}
		if rec == nil {
			return nil, ErrNoAccount
		}
	}
	if rec.Status != integrations.StatusOK {
		return nil, ErrReconnect
	}
	raw, err := s.Ints.Secret(ctx, rec.ID)
	if err != nil {
		return nil, err
	}
	var sec struct {
		Refresh string `json:"refresh_token"`
		Project string `json:"project"`
	}
	if json.Unmarshal(raw, &sec) != nil || sec.Refresh == "" {
		return nil, ErrNoAccount
	}
	return &account{id: rec.ID, refresh: sec.Refresh, project: sec.Project}, nil
}

func (s *Service) client(ctx context.Context, a *account) (*http.Client, error) {
	sum := sha256.Sum256([]byte(a.refresh))
	key := a.id + ":" + hex.EncodeToString(sum[:6])
	s.mu.Lock()
	defer s.mu.Unlock()
	if c, ok := s.clients[key]; ok {
		return c, nil
	}
	flow := s.FlowB
	if a.project == "a" && s.FlowA != nil {
		flow = s.FlowA
	}
	if flow == nil {
		return nil, ErrNoAccount
	}
	c := flow.Client(context.WithoutCancel(ctx), a.refresh) // the token source outlives this request
	s.clients[key] = c
	return c, nil
}

// Forget drops cached clients for an account (after disconnect or reconnect).
func (s *Service) Forget(id string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for k := range s.clients {
		if strings.HasPrefix(k, id+":") {
			delete(s.clients, k)
		}
	}
}

// Request is one proxied call.
type Request struct {
	Account, Product, Method, Path, RawQuery string
	Body                                     []byte
	ContentType                              string
}

// Response is Google's answer.
type Response struct {
	Status      int
	Body        []byte
	ContentType string
}

// MaxBody bounds a request body (Gmail send with attachments is the largest legitimate case).
const MaxBody = 40 << 20

// Do forwards the call. Step-up for destructive calls is the caller's job (see Match).
func (s *Service) Do(ctx context.Context, q Request) (*Response, error) {
	if ok, _ := Match(q.Product, q.Method, q.Path); !ok {
		return nil, ErrNotAllowed
	}
	if len(q.Body) > MaxBody {
		return nil, ErrTooLarge
	}
	if strings.ContainsAny(q.RawQuery, "\r\n") {
		return nil, ErrNotAllowed
	}
	if _, err := url.ParseQuery(q.RawQuery); err != nil {
		return nil, ErrNotAllowed
	}
	a, err := s.account(ctx, q.Account, q.Product)
	if err != nil {
		return nil, err
	}
	hc, err := s.client(ctx, a)
	if err != nil {
		return nil, err
	}
	base := strings.TrimRight(s.Bases[q.Product], "/")
	u := base + (&url.URL{Path: q.Path}).EscapedPath() // ids may contain '#' or '@'
	if q.RawQuery != "" {
		u += "?" + q.RawQuery
	}
	var rd io.Reader
	if len(q.Body) > 0 {
		rd = bytes.NewReader(q.Body)
	}
	req, err := http.NewRequestWithContext(ctx, q.Method, u, rd)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Accept", "application/json")
	if q.ContentType != "" {
		req.Header.Set("Content-Type", q.ContentType)
	}
	resp, err := hc.Do(req)
	if err != nil {
		if strings.Contains(err.Error(), "invalid_grant") || strings.Contains(err.Error(), "oauth2") {
			_ = s.Ints.SetStatus(ctx, a.id, integrations.StatusExpired)
			s.Forget(a.id)
			return nil, ErrReconnect
		}
		return nil, ErrUpstream
	}
	defer func() { _ = resp.Body.Close() }()
	b, err := io.ReadAll(io.LimitReader(resp.Body, MaxBody))
	if err != nil {
		return nil, ErrUpstream
	}
	return &Response{Status: resp.StatusCode, Body: b, ContentType: resp.Header.Get("Content-Type")}, nil
}
