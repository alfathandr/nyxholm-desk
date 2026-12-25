package cfx

import (
	"context"
	"fmt"
	"net/http"
	"time"
)

// Notifier is the subset of the monitor notifier used for CF-11 alerts.
type Notifier interface {
	Notify(ctx context.Context, kind, severity, title, body, ref string)
}

// Watch raises alerts for tunnels that are down and for certificates that are not active (CF-11). Domain expiry is raised by
// the existing RDAP watcher. Each condition alerts once until it clears.
func (s *Service) Watch(ctx context.Context, n Notifier) {
	accs, err := s.List(ctx)
	if err != nil {
		return
	}
	live := map[string]bool{}
	raise := func(key, kind, title, body string) {
		live[key] = true
		var at int64
		if s.DB.QueryRowContext(ctx, `SELECT at FROM cf_alerts WHERE k=?`, key).Scan(&at) == nil {
			return
		}
		_, _ = s.DB.ExecContext(ctx, `INSERT INTO cf_alerts(k,at) VALUES(?,?)`, key, s.Now().Unix())
		n.Notify(ctx, kind, "danger", title, body, "/cloudflare")
	}
	for _, a := range accs {
		tok, err := s.token(ctx, a.ID)
		if err != nil {
			continue
		}
		for _, ca := range a.Accounts {
			var tunnels []struct {
				ID     string `json:"id"`
				Name   string `json:"name"`
				Status string `json:"status"`
			}
			if s.get(ctx, tok, "/accounts/"+ca.ID+"/cfd_tunnel", "is_deleted=false", &tunnels) == nil {
				for _, t := range tunnels {
					if t.Status == "down" {
						raise("tunnel:"+t.ID, "cf.tunnel", "Tunnel down", fmt.Sprintf("Cloudflare tunnel %s is down.", t.Name))
					}
				}
			}
		}
		var zones []struct {
			ID   string `json:"id"`
			Name string `json:"name"`
		}
		if s.get(ctx, tok, "/zones", "per_page=50", &zones) != nil {
			continue
		}
		for _, z := range zones {
			var packs []struct {
				ID     string `json:"id"`
				Status string `json:"status"`
			}
			if s.get(ctx, tok, "/zones/"+z.ID+"/ssl/certificate_packs", "", &packs) != nil {
				continue
			}
			for _, p := range packs {
				switch p.Status {
				case "active", "pending_validation", "initializing", "pending_issuance", "pending_deployment":
				default:
					raise("cert:"+p.ID, "cf.ssl", "Certificate problem", fmt.Sprintf("The edge certificate for %s is %s.", z.Name, p.Status))
				}
			}
		}
	}
	// Clear alerts whose condition is gone so a recurrence alerts again.
	rows, err := s.DB.QueryContext(ctx, `SELECT k FROM cf_alerts`)
	if err != nil {
		return
	}
	var stale []string
	for rows.Next() {
		var k string
		if rows.Scan(&k) == nil && !live[k] {
			stale = append(stale, k)
		}
	}
	_ = rows.Close()
	for _, k := range stale {
		_, _ = s.DB.ExecContext(ctx, `DELETE FROM cf_alerts WHERE k=?`, k)
	}
}

// Run checks every 10 minutes until ctx ends.
func (s *Service) Run(ctx context.Context, n Notifier) {
	t := time.NewTicker(10 * time.Minute)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			s.Watch(ctx, n)
		}
	}
}

var _ = http.StatusOK
