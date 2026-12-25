package server

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"strconv"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

// ListAudit returns audit entries newest first with an opaque cursor ("<unix>:<id>", base64url).
func (f *Features) ListAudit(ctx context.Context, req api.ListAuditRequestObject) (api.ListAuditResponseObject, error) {
	limit := int64(50)
	if req.Params.Limit != nil {
		limit = int64(*req.Params.Limit)
	}
	p := db.ListAuditParams{PageLimit: limit + 1}
	if req.Params.Action != nil {
		p.Action = *req.Params.Action
	}
	if req.Params.Cursor != nil {
		at, id, ok := decodeCursor(*req.Params.Cursor)
		if !ok {
			return nil, problem.ErrBadRequest
		}
		p.CursorAt, p.CursorID = at, id
	}
	rows, err := f.St.ListAudit(ctx, p)
	if err != nil {
		return nil, err
	}
	var next *string
	if int64(len(rows)) > limit {
		rows = rows[:limit]
		c := encodeCursor(rows[len(rows)-1].At, rows[len(rows)-1].ID)
		next = &c
	}
	items := make([]api.AuditEntry, 0, len(rows))
	for _, r := range rows {
		e := api.AuditEntry{Id: r.ID, At: time.Unix(r.At, 0).UTC(), Action: r.Action, Outcome: api.AuditEntryOutcome(r.Outcome)}
		if r.Actor != "" {
			a := r.Actor
			e.Actor = &a
		}
		if r.Ip != "" {
			ip := r.Ip
			e.Ip = &ip
		}
		if d := parseDetail(r.Detail); len(d) > 0 {
			e.Detail = &d
		}
		items = append(items, e)
	}
	return api.ListAudit200JSONResponse{Items: items, NextCursor: next}, nil
}

func encodeCursor(at int64, id string) string {
	return base64.RawURLEncoding.EncodeToString([]byte(strconv.FormatInt(at, 10) + ":" + id))
}

func decodeCursor(c string) (int64, string, bool) {
	raw, err := base64.RawURLEncoding.DecodeString(c)
	if err != nil {
		return 0, "", false
	}
	at, id, ok := strings.Cut(string(raw), ":")
	n, err := strconv.ParseInt(at, 10, 64)
	if !ok || err != nil || n <= 0 || len(id) == 0 || len(id) > 64 {
		return 0, "", false
	}
	return n, id, true
}

// GetSystemStatus reports component health (Settings → System status).
func (f *Features) GetSystemStatus(ctx context.Context, _ api.GetSystemStatusRequestObject) (api.GetSystemStatusResponseObject, error) {
	comps := f.Status.Run(ctx)
	out := make([]api.SystemComponent, 0, len(comps))
	for _, c := range comps {
		c := c
		sc := api.SystemComponent{Id: c.ID, Status: api.SystemComponentStatus(c.Status), CheckedAt: &c.CheckedAt}
		if c.Detail != "" {
			d := c.Detail
			sc.Detail = &d
		}
		out = append(out, sc)
	}
	res := api.GetSystemStatus200JSONResponse{Version: f.Status.Version, Components: out}
	if f.Status.Build != "" {
		b := f.Status.Build
		res.Build = &b
	}
	return res, nil
}

func parseDetail(raw string) map[string]string {
	var m map[string]string
	if err := json.Unmarshal([]byte(raw), &m); err != nil {
		return nil
	}
	return m
}
