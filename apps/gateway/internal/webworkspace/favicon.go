// Package webworkspace serves bookmark icons to authenticated Nyxholm users.
package webworkspace

import (
	"io"
	"net/http"
	"net/url"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/egress"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

const maxIcon = 256 * 1024

func IconHandler() http.Handler {
	client := egress.NewPolicy("*").Client(6 * time.Second)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		favicon(w, r, client)
	})
}

func favicon(w http.ResponseWriter, r *http.Request, client *http.Client) {
	site, err := url.Parse(r.URL.Query().Get("url"))
	if err != nil || site.Scheme != "https" || site.Hostname() == "" || site.Port() != "" || site.User != nil {
		problem.BadRequest(w, r)
		return
	}
	target := url.URL{Scheme: "https", Host: site.Host, Path: "/favicon.ico"}
	req, err := http.NewRequestWithContext(r.Context(), http.MethodGet, target.String(), nil)
	if err != nil {
		problem.BadRequest(w, r)
		return
	}
	req.Header.Set("Accept", "image/*")
	res, err := client.Do(req)
	if err != nil {
		problem.NotFound(w, r)
		return
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusOK {
		problem.NotFound(w, r)
		return
	}
	data, err := io.ReadAll(io.LimitReader(res.Body, maxIcon+1))
	if err != nil || len(data) > maxIcon {
		problem.NotFound(w, r)
		return
	}
	media := http.DetectContentType(data)
	switch media {
	case "image/x-icon", "image/png", "image/webp", "image/gif", "image/jpeg":
		w.Header().Set("Content-Type", media)
	default:
		problem.NotFound(w, r)
		return
	}
	w.Header().Set("Cache-Control", "private, max-age=3600")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	_, _ = w.Write(data)
}
