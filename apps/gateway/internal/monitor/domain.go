package monitor

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"regexp"
	"strings"
	"time"
)

var domainRe = regexp.MustCompile(`^(?i:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$`)

// ValidDomain reports whether s is a plausible registrable domain.
func ValidDomain(s string) bool { return len(s) <= 253 && domainRe.MatchString(s) }

// RDAPURL picks the RDAP endpoint (UP-08): .id uses PANDI's server, everything else the IANA bootstrap redirector.
func RDAPURL(domain string) string {
	if strings.HasSuffix(domain, ".id") {
		return "https://rdap.pandi.id/rdap/domain/" + domain
	}
	return "https://rdap.org/domain/" + domain
}

// ParseRDAPExpiry extracts the expiration event from an RDAP domain response.
func ParseRDAPExpiry(body []byte) (time.Time, error) {
	var r struct {
		Events []struct {
			Action string `json:"eventAction"`
			Date   string `json:"eventDate"`
		} `json:"events"`
	}
	if err := json.Unmarshal(body, &r); err != nil {
		return time.Time{}, err
	}
	for _, e := range r.Events {
		if e.Action == "expiration" {
			return time.Parse(time.RFC3339, e.Date)
		}
	}
	return time.Time{}, errors.New("no expiration event")
}

// Domains tracks registration expiry (UP-08), alerting at 30, 14 and 7 days.
type Domains struct {
	DB       *sql.DB
	HTTP     *http.Client
	Notifier *Notifier
	Engine   *Engine
	URL      func(domain string) string // injectable for tests
	Now      func() time.Time
}

// NewDomains creates the tracker.
func NewDomains(db *sql.DB, hc *http.Client, n *Notifier) *Domains {
	return &Domains{DB: db, HTTP: hc, Notifier: n, Engine: NewEngine(nil), URL: RDAPURL, Now: time.Now}
}

// DomainStatus is one domain with days remaining.
type DomainStatus struct {
	Domain    string `json:"domain"`
	ExpiresAt int64  `json:"expiresAt"`
	Days      int    `json:"days"`
	CheckedAt int64  `json:"checkedAt"`
	RenewURL  string `json:"renewUrl"`
}

// Add registers a domain and reads it immediately.
func (d *Domains) Add(ctx context.Context, domain string) error {
	domain = strings.ToLower(strings.TrimSpace(domain))
	if !ValidDomain(domain) {
		return fmt.Errorf("monitor: invalid domain")
	}
	if _, err := d.DB.ExecContext(ctx, `INSERT OR IGNORE INTO domain_expiry(domain,expires_at,checked_at) VALUES(?,0,0)`, domain); err != nil {
		return err
	}
	return d.Refresh(ctx, domain)
}

// Remove forgets a domain.
func (d *Domains) Remove(ctx context.Context, domain string) error {
	_, err := d.DB.ExecContext(ctx, `DELETE FROM domain_expiry WHERE domain=?`, domain)
	return err
}

// Refresh reads one domain's expiry via RDAP and raises alerts.
func (d *Domains) Refresh(ctx context.Context, domain string) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, d.URL(domain), nil)
	if err != nil {
		return err
	}
	req.Header.Set("Accept", "application/rdap+json, application/json")
	resp, err := d.HTTP.Do(req)
	if err != nil {
		return err
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("rdap status %d", resp.StatusCode)
	}
	buf := make([]byte, 0, 64<<10)
	tmp := make([]byte, 8192)
	for len(buf) < 1<<20 {
		n, rerr := resp.Body.Read(tmp)
		buf = append(buf, tmp[:n]...)
		if rerr != nil {
			break
		}
	}
	exp, err := ParseRDAPExpiry(buf)
	if err != nil {
		return err
	}
	if _, err := d.DB.ExecContext(ctx, `UPDATE domain_expiry SET expires_at=?, checked_at=? WHERE domain=?`, exp.Unix(), d.Now().Unix(), domain); err != nil {
		return err
	}
	days := int(exp.Sub(d.Now()).Hours() / 24)
	for _, limit := range []int{7, 14, 30} {
		rule := fmt.Sprintf("domain:%d", limit)
		active := days < limit && (limit == 7 || days >= map[int]int{14: 7, 30: 14}[limit])
		for _, ev := range d.Engine.Eval(domain, []Condition{{Rule: rule, Active: active, Title: fmt.Sprintf("%s expires in %d days", domain, max(days, 0)), Body: "Renew the domain at DomaiNesia."}}) {
			d.Notifier.Notify(ctx, "domain", "warning", ev.Title, ev.Body, "domain:"+domain)
		}
	}
	return nil
}

// RefreshAll reads every tracked domain (daily).
func (d *Domains) RefreshAll(ctx context.Context) {
	list, _ := d.List(ctx)
	for _, s := range list {
		_ = d.Refresh(ctx, s.Domain)
	}
}

// List returns tracked domains, soonest expiry first.
func (d *Domains) List(ctx context.Context) ([]DomainStatus, error) {
	rows, err := d.DB.QueryContext(ctx, `SELECT domain, expires_at, checked_at FROM domain_expiry ORDER BY CASE WHEN expires_at=0 THEN 1 ELSE 0 END, expires_at`)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	out := []DomainStatus{}
	for rows.Next() {
		var s DomainStatus
		if rows.Scan(&s.Domain, &s.ExpiresAt, &s.CheckedAt) == nil {
			if s.ExpiresAt > 0 {
				s.Days = int(time.Unix(s.ExpiresAt, 0).Sub(d.Now()).Hours() / 24)
			}
			s.RenewURL = "https://my.domainesia.com/clientarea.php?action=domains"
			out = append(out, s)
		}
	}
	return out, rows.Err()
}
