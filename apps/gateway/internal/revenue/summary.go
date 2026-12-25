package revenue

import (
	"sort"
	"time"
)

// Category groups Midtrans payment types the way the dashboard shows them (REV-06).
func Category(paymentType string) string {
	switch paymentType {
	case "bank_transfer", "echannel", "permata", "bca_klikpay", "bri_epay", "cimb_clicks", "danamon_online", "bca_klikbca":
		return "va"
	case "qris":
		return "qris"
	case "gopay", "shopeepay", "dana", "ovo", "linkaja", "akulaku":
		return "ewallet"
	case "credit_card", "cstore", "kredivo":
		if paymentType == "credit_card" {
			return "card"
		}
		return "other"
	}
	return "other"
}

// IsRevenue reports whether a transaction counts toward revenue.
func IsRevenue(status, fraud string) bool {
	switch status {
	case "settlement":
		return true
	case "capture":
		return fraud == "" || fraud == "accept"
	}
	return false
}

// Outcome classifies a status for the success rate and pending/failed/expired counters.
func Outcome(status string) string {
	switch status {
	case "settlement", "capture":
		return "success"
	case "pending", "authorize":
		return "pending"
	case "expire":
		return "expired"
	case "deny", "cancel", "failure":
		return "failed"
	case "refund", "partial_refund", "chargeback", "partial_chargeback":
		return "refunded"
	}
	return "other"
}

// Row is a stored transaction.
type Row struct {
	OrderID     string `json:"orderId"`
	Amount      int64  `json:"amount"`
	Status      string `json:"status"`
	PaymentType string `json:"paymentType"`
	CreatedAt   int64  `json:"createdAt"`
	Fraud       string `json:"-"`
}

// DayPoint is one day of the line chart with the same day of the comparison period.
type DayPoint struct {
	Date    string `json:"date"`
	Revenue int64  `json:"revenue"`
	Prev    int64  `json:"prev"`
}

// Method is revenue per payment category.
type Method struct {
	Method  string `json:"method"`
	Revenue int64  `json:"revenue"`
	Count   int    `json:"count"`
}

// Summary is the Revenue page payload.
type Summary struct {
	Days        int        `json:"days"`
	Today       int64      `json:"today"`
	Week        int64      `json:"week"`
	Month       int64      `json:"month"`
	Revenue     int64      `json:"revenue"`
	PrevRevenue int64      `json:"prevRevenue"`
	Count       int        `json:"count"`
	SuccessRate float64    `json:"successRate"`
	Pending     int        `json:"pending"`
	Failed      int        `json:"failed"`
	Expired     int        `json:"expired"`
	Series      []DayPoint `json:"series"`
	ByMethod    []Method   `json:"byMethod"`
	Recent      []Row      `json:"recent"`
}

func dayStart(t time.Time) time.Time {
	t = t.In(jakarta)
	return time.Date(t.Year(), t.Month(), t.Day(), 0, 0, 0, 0, jakarta)
}

// Summarize aggregates `rows` for the last `days` WIB days ending today, comparing with the `days` before them.
// Week starts on Monday, month on the 1st (WIB).
func Summarize(rows []Row, now time.Time, days int) Summary {
	if days < 1 {
		days = 1
	}
	today := dayStart(now)
	from := today.AddDate(0, 0, -(days - 1))
	prevFrom := from.AddDate(0, 0, -days)
	wd := (int(today.Weekday()) + 6) % 7
	weekFrom := today.AddDate(0, 0, -wd)
	monthFrom := time.Date(today.Year(), today.Month(), 1, 0, 0, 0, 0, jakarta)

	s := Summary{Days: days, Series: make([]DayPoint, days), ByMethod: []Method{}, Recent: []Row{}}
	for i := range s.Series {
		s.Series[i].Date = from.AddDate(0, 0, i).Format("2006-01-02")
	}
	methods := map[string]*Method{}
	var success, finished int
	for _, r := range rows {
		at := time.Unix(r.CreatedAt, 0).In(jakarta)
		rev := IsRevenue(r.Status, r.Fraud)
		if rev {
			if !at.Before(today) {
				s.Today += r.Amount
			}
			if !at.Before(weekFrom) {
				s.Week += r.Amount
			}
			if !at.Before(monthFrom) {
				s.Month += r.Amount
			}
		}
		switch {
		case !at.Before(from) && at.Before(today.AddDate(0, 0, 1)):
			if rev {
				s.Revenue += r.Amount
				s.Count++
				idx := int(dayStart(at).Sub(from).Hours()/24 + 0.5)
				if idx >= 0 && idx < days {
					s.Series[idx].Revenue += r.Amount
				}
				m := methods[Category(r.PaymentType)]
				if m == nil {
					m = &Method{Method: Category(r.PaymentType)}
					methods[m.Method] = m
				}
				m.Revenue += r.Amount
				m.Count++
			}
			switch Outcome(r.Status) {
			case "success":
				success++
				finished++
			case "failed", "expired":
				finished++
			}
			switch Outcome(r.Status) {
			case "pending":
				s.Pending++
			case "failed":
				s.Failed++
			case "expired":
				s.Expired++
			}
		case !at.Before(prevFrom) && at.Before(from):
			if rev {
				s.PrevRevenue += r.Amount
				idx := int(dayStart(at).Sub(prevFrom).Hours()/24 + 0.5)
				if idx >= 0 && idx < days {
					s.Series[idx].Prev += r.Amount
				}
			}
		}
	}
	if finished > 0 {
		s.SuccessRate = float64(success) / float64(finished)
	}
	for _, m := range methods {
		s.ByMethod = append(s.ByMethod, *m)
	}
	sort.Slice(s.ByMethod, func(i, j int) bool {
		if s.ByMethod[i].Revenue != s.ByMethod[j].Revenue {
			return s.ByMethod[i].Revenue > s.ByMethod[j].Revenue
		}
		return s.ByMethod[i].Method < s.ByMethod[j].Method
	})
	recent := append(make([]Row, 0, len(rows)), rows...)
	sort.Slice(recent, func(i, j int) bool { return recent[i].CreatedAt > recent[j].CreatedAt })
	if len(recent) > 20 {
		recent = recent[:20]
	}
	s.Recent = recent
	return s
}
