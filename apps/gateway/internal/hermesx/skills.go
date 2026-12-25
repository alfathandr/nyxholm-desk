package hermesx

import (
	"context"
	"encoding/json"
	"net/http"
	"net/url"
	"strings"
	"time"
)

func isSkillList(body []byte) bool {
	var items []json.RawMessage
	if json.Unmarshal(body, &items) == nil && items != nil {
		return true
	}
	var wrapped struct {
		Data   []json.RawMessage `json:"data"`
		Skills []json.RawMessage `json:"skills"`
	}
	return json.Unmarshal(body, &wrapped) == nil && (wrapped.Data != nil || wrapped.Skills != nil)
}

// ListSkills uses the profile's API server first. Older installations may expose
// the installed inventory through a dashboard on the same configured origin.
func (s *Service) ListSkills(ctx context.Context, id string) ([]byte, error) {
	rec, err := s.loadOne(ctx, id)
	if err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	code, body, _, err := s.doJSON(ctx, rec.BaseURL, rec.Slug, rec.key, rec.AllowPrivate, http.MethodGet, "/v1/skills", "", nil)
	if err != nil {
		return nil, err
	}
	if code == http.StatusOK && isSkillList(body) {
		return body, nil
	}
	if code != http.StatusNotFound && code != http.StatusMethodNotAllowed && code != http.StatusNotImplemented && code != http.StatusOK {
		return nil, upstreamHTTPError(code, body, rec.key)
	}

	slug, err := profileSlug(rec.BaseURL, rec.Slug)
	if err != nil {
		return nil, err
	}
	base := strings.TrimSuffix(rec.BaseURL, "/p/"+slug)
	query := url.Values{}
	if slug != "" {
		query.Set("profile", slug)
	}
	code, body, _, err = s.doJSON(ctx, base, "", rec.key, rec.AllowPrivate, http.MethodGet, "/api/skills", query.Encode(), nil)
	if err != nil {
		return nil, err
	}
	if code != http.StatusOK {
		return nil, upstreamHTTPError(code, body, rec.key)
	}
	if !isSkillList(body) {
		return nil, ErrUpstream
	}
	return body, nil
}
