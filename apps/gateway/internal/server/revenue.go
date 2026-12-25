package server

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/revenue"
)

var (
	errRevNotConnected = problem.Err(http.StatusConflict, "not_connected", "Midtrans is not connected")
	errRevKeyRejected  = problem.Err(http.StatusBadRequest, "midtrans_key_rejected", "Midtrans did not accept this key")
)

func revErr(err error) error {
	switch {
	case errors.Is(err, revenue.ErrNotConnected):
		return errRevNotConnected
	case errors.Is(err, revenue.ErrAuth):
		return errRevKeyRejected
	case errors.Is(err, revenue.ErrBadOrder):
		return problem.ErrBadRequest
	case errors.Is(err, revenue.ErrUpstream):
		return problem.ErrBadGateway
	}
	return err
}

// GetRevenueSummary returns the aggregate view (REV-06).
func (f *Features) GetRevenueSummary(ctx context.Context, req api.GetRevenueSummaryRequestObject) (api.GetRevenueSummaryResponseObject, error) {
	days := 30
	if req.Params.Days != nil {
		days = *req.Params.Days
	}
	s, err := f.Rev.Summary(ctx, days)
	if err != nil {
		return nil, err
	}
	return api.GetRevenueSummary200JSONResponse(toMap(s)), nil
}

// GetRevenueConnection reports the connection state; the key is never returned.
func (f *Features) GetRevenueConnection(ctx context.Context, _ api.GetRevenueConnectionRequestObject) (api.GetRevenueConnectionResponseObject, error) {
	i, err := f.Rev.Info(ctx)
	if err != nil {
		return nil, err
	}
	return api.GetRevenueConnection200JSONResponse(toMap(i)), nil
}

// PutRevenueConnection verifies and stores the key (step-up enforced by the gate).
func (f *Features) PutRevenueConnection(ctx context.Context, req api.PutRevenueConnectionRequestObject) (api.PutRevenueConnectionResponseObject, error) {
	if err := f.Rev.Connect(ctx, req.Body.Key, deref(req.Body.Sandbox)); err != nil {
		f.record(ctx, "revenue.connect", "failure", nil)
		return nil, revErr(err)
	}
	f.record(ctx, "revenue.connect", "success", map[string]string{"sandbox": boolStr(deref(req.Body.Sandbox))})
	i, _ := f.Rev.Info(ctx)
	return api.PutRevenueConnection200JSONResponse(toMap(i)), nil
}

func boolStr(b bool) string {
	if b {
		return "true"
	}
	return "false"
}

// DeleteRevenueConnection removes the key (and optionally the cached rows).
func (f *Features) DeleteRevenueConnection(ctx context.Context, req api.DeleteRevenueConnectionRequestObject) (api.DeleteRevenueConnectionResponseObject, error) {
	if err := f.Rev.Disconnect(ctx, deref(req.Params.Purge)); err != nil {
		return nil, err
	}
	f.record(ctx, "revenue.disconnect", "success", nil)
	return api.DeleteRevenueConnection204Response{}, nil
}

// TestRevenueConnection checks that the stored key can read (REV-04).
func (f *Features) TestRevenueConnection(ctx context.Context, _ api.TestRevenueConnectionRequestObject) (api.TestRevenueConnectionResponseObject, error) {
	if err := f.Rev.Test(ctx); err != nil {
		return nil, revErr(err)
	}
	return api.TestRevenueConnection200JSONResponse{"ok": true}, nil
}

// SyncRevenue re-checks pending orders now.
func (f *Features) SyncRevenue(ctx context.Context, _ api.SyncRevenueRequestObject) (api.SyncRevenueResponseObject, error) {
	n, err := f.Rev.Sync(ctx)
	if err != nil {
		return nil, revErr(err)
	}
	return api.SyncRevenue200JSONResponse{"updated": n}, nil
}

// AddRevenueOrders fetches the given orders from Midtrans (its public API has no transaction list).
func (f *Features) AddRevenueOrders(ctx context.Context, req api.AddRevenueOrdersRequestObject) (api.AddRevenueOrdersResponseObject, error) {
	added, missing := 0, 0
	for _, id := range req.Body.OrderIds {
		switch err := f.Rev.Ingest(ctx, id); {
		case err == nil:
			added++
		case errors.Is(err, revenue.ErrNotFound):
			missing++
		default:
			return nil, revErr(err)
		}
	}
	return api.AddRevenueOrders200JSONResponse{"added": added, "notFound": missing}, nil
}

// MidtransHook receives HTTP notifications at /hooks/midtrans. It trusts nothing in the body except the order id, which is
// only used to ask Midtrans for the real state. It always answers 200 so a failing lookup never leaks anything or causes retries.
func (f *Features) MidtransHook() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer func() { _ = r.Body.Close() }()
		b, err := io.ReadAll(io.LimitReader(r.Body, 64<<10))
		if err == nil {
			var n struct {
				OrderID string `json:"order_id"`
			}
			if json.Unmarshal(b, &n) == nil && n.OrderID != "" {
				ctx, cancel := context.WithTimeout(r.Context(), 10*time.Second)
				if err := f.Rev.Notify(ctx, n.OrderID); err != nil && f.Log != nil {
					f.Log.Debug("midtrans notification not applied")
				}
				cancel()
			}
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"ok":true}`))
	})
}
