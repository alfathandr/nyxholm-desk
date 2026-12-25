package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/tradingx"
)

var errTradingUnavailable = problem.Err(http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")

func (f *Features) tradingReady() error {
	if f.Trading == nil {
		return errTradingUnavailable
	}
	return nil
}

func mapTradingErr(err error) error {
	var up *tradingx.UpstreamProblem
	if errors.As(err, &up) {
		msg := up.Title
		if up.Detail != "" {
			msg = up.Detail
		}
		return problem.Err(up.Status, up.Code, msg)
	}
	return problem.Err(http.StatusBadGateway, "trading_unavailable", "Trading engine is unavailable")
}

func requestIdempotencyKey(ctx context.Context) string {
	if r := httpctx.Request(ctx); r != nil {
		return r.Header.Get("Idempotency-Key")
	}
	return ""
}

func (f *Features) GetTradingStatus(ctx context.Context, _ api.GetTradingStatusRequestObject) (api.GetTradingStatusResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	var out api.TradingStatus
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/status", nil, "", &out); err != nil {
		return nil, mapTradingErr(err)
	}
	return api.GetTradingStatus200JSONResponse(out), nil
}

func (f *Features) SetTradingMode(ctx context.Context, req api.SetTradingModeRequestObject) (api.SetTradingModeResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	var out api.TradingStatus
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodPut, "/v1/trading/mode", req.Body, requestIdempotencyKey(ctx), &out); err != nil {
		f.record(ctx, "trading.mode.set", "failure", map[string]string{"mode": string(req.Body.Mode)})
		return nil, mapTradingErr(err)
	}
	f.record(ctx, "trading.mode.set", "success", map[string]string{"mode": string(out.Mode)})
	if out.Mode == api.Real {
		f.notifyManualReal(ctx, manualRealAction{Verb: "ganti mode ke real", Instrument: out.Instrument})
	}
	return api.SetTradingMode200JSONResponse(out), nil
}

func (f *Features) GetTradingAccount(ctx context.Context, _ api.GetTradingAccountRequestObject) (api.GetTradingAccountResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	var out api.TradingAccount
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/account", nil, "", &out); err != nil {
		return nil, mapTradingErr(err)
	}
	return api.GetTradingAccount200JSONResponse(out), nil
}

type tradingCandlesWithStructuresResponse struct {
	api.TradingCandlesResponse
	Structures *publicChartStructures `json:"structures,omitempty"`
}

func (r tradingCandlesWithStructuresResponse) VisitGetTradingCandlesResponse(w http.ResponseWriter) error {
	var buf bytes.Buffer
	if err := json.NewEncoder(&buf).Encode(r); err != nil {
		return err
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_, err := buf.WriteTo(w)
	return err
}

func (f *Features) GetTradingCandles(ctx context.Context, req api.GetTradingCandlesRequestObject) (api.GetTradingCandlesResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	q := url.Values{}
	q.Set("timeframe", string(req.Params.Timeframe))
	if req.Params.Count != nil {
		q.Set("count", strconv.Itoa(*req.Params.Count))
	}
	if req.Params.From != nil {
		q.Set("from", req.Params.From.UTC().Format(time.RFC3339))
	}
	if req.Params.To != nil {
		q.Set("to", req.Params.To.UTC().Format(time.RFC3339))
	}
	var out tradingCandlesWithStructuresResponse
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/candles?"+q.Encode(), nil, "", &out); err != nil {
		return nil, mapTradingErr(err)
	}
	if out.Structures != nil {
		out.Structures = sanitizePublicChartStructures(out.Structures)
	}
	return out, nil
}

func (f *Features) ListTradingPositions(ctx context.Context, _ api.ListTradingPositionsRequestObject) (api.ListTradingPositionsResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	var out api.TradingPositionsResponse
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/positions", nil, "", &out); err != nil {
		return nil, mapTradingErr(err)
	}
	return api.ListTradingPositions200JSONResponse(out), nil
}

func (f *Features) OpenTradingPosition(ctx context.Context, req api.OpenTradingPositionRequestObject) (api.OpenTradingPositionResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	real, gerr := f.tradingWriteGate(ctx, true, "open")
	if gerr != nil {
		return nil, gerr
	}
	var out api.TradingOperationAck
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodPost, "/v1/trading/positions", req.Body, requestIdempotencyKey(ctx), &out); err != nil {
		f.record(ctx, "trading.position.open", "failure", nil)
		return nil, mapTradingErr(err)
	}
	f.record(ctx, "trading.position.open", "success", map[string]string{"mode": string(out.Mode), "op": out.OperationId})
	if real || out.Mode == api.Real {
		b := req.Body
		f.notifyManualReal(ctx, manualRealAction{
			Verb: "buka posisi", Instrument: optStr(b.Instrument), Side: string(b.Side), Volume: b.Volume,
			PositionID: optStr(out.PositionId), StopLoss: b.StopLoss, TakeProfit: optStr(b.TakeProfit),
		})
	}
	return api.OpenTradingPosition202JSONResponse(out), nil
}

func (f *Features) CloseTradingPosition(ctx context.Context, req api.CloseTradingPositionRequestObject) (api.CloseTradingPositionResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	path := "/v1/trading/positions/" + url.PathEscape(req.Id)
	if req.Params.Volume != nil && *req.Params.Volume != "" {
		path += "?volume=" + url.QueryEscape(*req.Params.Volume)
	}
	real, gerr := f.tradingWriteGate(ctx, true, "close")
	if gerr != nil {
		return nil, gerr
	}
	var out api.TradingOperationAck
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodDelete, path, nil, requestIdempotencyKey(ctx), &out); err != nil {
		f.record(ctx, "trading.position.close", "failure", map[string]string{"id": req.Id})
		return nil, mapTradingErr(err)
	}
	f.record(ctx, "trading.position.close", "success", map[string]string{"id": req.Id, "mode": string(out.Mode)})
	if real || out.Mode == api.Real {
		a := manualRealAction{Verb: "tutup posisi", PositionID: req.Id}
		if req.Params.Volume != nil && strings.TrimSpace(*req.Params.Volume) != "" {
			a.Verb, a.Volume = "tutup sebagian posisi", strings.TrimSpace(*req.Params.Volume)
		}
		f.notifyManualReal(ctx, a)
	}
	return api.CloseTradingPosition202JSONResponse(out), nil
}

func (f *Features) ListTradingOrders(ctx context.Context, _ api.ListTradingOrdersRequestObject) (api.ListTradingOrdersResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	var out api.TradingOrdersResponse
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/orders", nil, "", &out); err != nil {
		return nil, mapTradingErr(err)
	}
	return api.ListTradingOrders200JSONResponse(out), nil
}

func (f *Features) PlaceTradingOrder(ctx context.Context, req api.PlaceTradingOrderRequestObject) (api.PlaceTradingOrderResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	real, gerr := f.tradingWriteGate(ctx, true, "place_order")
	if gerr != nil {
		return nil, gerr
	}
	var out api.TradingOperationAck
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodPost, "/v1/trading/orders", req.Body, requestIdempotencyKey(ctx), &out); err != nil {
		return nil, mapTradingErr(err)
	}
	if real || out.Mode == api.Real {
		b := req.Body
		verb := "pasang order " + string(b.OrderType)
		if b.OrderType == api.TradingPlaceOrderRequestOrderType("sltp") {
			verb = "atur SL/TP posisi"
		}
		a := manualRealAction{
			Verb: verb, Instrument: optStr(b.Instrument), Volume: optStr(b.Volume), Price: optStr(b.Price),
			PositionID: optStr(b.PositionId), StopLoss: optStr(b.StopLoss), TakeProfit: optStr(b.TakeProfit),
		}
		if b.Side != nil {
			a.Side = string(*b.Side)
		}
		f.notifyManualReal(ctx, a)
	}
	return api.PlaceTradingOrder202JSONResponse(out), nil
}

func (f *Features) ModifyTradingOrder(ctx context.Context, req api.ModifyTradingOrderRequestObject) (api.ModifyTradingOrderResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	path := "/v1/trading/orders/" + url.PathEscape(req.Id)
	real, gerr := f.tradingWriteGate(ctx, true, "modify_order")
	if gerr != nil {
		return nil, gerr
	}
	var out api.TradingOperationAck
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodPatch, path, req.Body, requestIdempotencyKey(ctx), &out); err != nil {
		return nil, mapTradingErr(err)
	}
	if real || out.Mode == api.Real {
		b := req.Body
		f.notifyManualReal(ctx, manualRealAction{
			Verb: "ubah SL/TP atau harga order", PositionID: optStr(out.PositionId), Price: optStr(b.Price),
			StopLoss: optStr(b.StopLoss), TakeProfit: optStr(b.TakeProfit), Detail: "ID order " + req.Id,
		})
	}
	return api.ModifyTradingOrder202JSONResponse(out), nil
}

func (f *Features) CancelTradingOrder(ctx context.Context, req api.CancelTradingOrderRequestObject) (api.CancelTradingOrderResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	path := "/v1/trading/orders/" + url.PathEscape(req.Id)
	real, gerr := f.tradingWriteGate(ctx, true, "cancel_order")
	if gerr != nil {
		return nil, gerr
	}
	var out api.TradingOperationAck
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodDelete, path, nil, requestIdempotencyKey(ctx), &out); err != nil {
		return nil, mapTradingErr(err)
	}
	if real || out.Mode == api.Real {
		f.notifyManualReal(ctx, manualRealAction{Verb: "batalkan order", Detail: "ID order " + req.Id})
	}
	return api.CancelTradingOrder202JSONResponse(out), nil
}

func (f *Features) ListTradingHistory(ctx context.Context, req api.ListTradingHistoryRequestObject) (api.ListTradingHistoryResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	q := url.Values{}
	if req.Params.Cursor != nil && *req.Params.Cursor != "" {
		q.Set("cursor", *req.Params.Cursor)
	}
	if req.Params.Limit != nil {
		q.Set("limit", strconv.Itoa(*req.Params.Limit))
	}
	if req.Params.Kind != nil {
		q.Set("kind", string(*req.Params.Kind))
	}
	if req.Params.Origin != nil {
		q.Set("origin", string(*req.Params.Origin))
	}
	path := "/v1/trading/history"
	if qs := q.Encode(); qs != "" {
		path += "?" + qs
	}
	var out api.TradingHistoryResponse
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, path, nil, "", &out); err != nil {
		return nil, mapTradingErr(err)
	}
	return api.ListTradingHistory200JSONResponse(out), nil
}

func (f *Features) GetTradingDemoProfile(ctx context.Context, _ api.GetTradingDemoProfileRequestObject) (api.GetTradingDemoProfileResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	var out api.TradingDemoProfile
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, "/v1/trading/demo/profile", nil, "", &out); err != nil {
		return nil, mapTradingErr(err)
	}
	return api.GetTradingDemoProfile200JSONResponse(out), nil
}

func (f *Features) UpdateTradingDemoProfile(ctx context.Context, req api.UpdateTradingDemoProfileRequestObject) (api.UpdateTradingDemoProfileResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	var out api.TradingDemoProfile
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodPut, "/v1/trading/demo/profile", req.Body, requestIdempotencyKey(ctx), &out); err != nil {
		return nil, mapTradingErr(err)
	}
	return api.UpdateTradingDemoProfile200JSONResponse(out), nil
}

func (f *Features) ResetTradingDemo(ctx context.Context, req api.ResetTradingDemoRequestObject) (api.ResetTradingDemoResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	path := "/v1/trading/demo/reset"
	// Opsional: reset juga status harian bot Python demo_sim (default false di engine).
	if r := httpctx.Request(ctx); r != nil && r.URL.Query().Get("cascadeBotDailyState") == "true" {
		path += "?cascadeBotDailyState=true"
	}
	var out api.TradingDemoProfile
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodPost, path, req.Body, requestIdempotencyKey(ctx), &out); err != nil {
		return nil, mapTradingErr(err)
	}
	return api.ResetTradingDemo200JSONResponse(out), nil
}

func (f *Features) GetTradingRiskLimits(ctx context.Context, req api.GetTradingRiskLimitsRequestObject) (api.GetTradingRiskLimitsResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	path := "/v1/trading/risk-limits"
	if req.Params.Instrument != nil {
		if inst := strings.TrimSpace(*req.Params.Instrument); inst != "" {
			path += "?instrument=" + url.QueryEscape(inst)
		}
	}
	var out api.TradingRiskLimits
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodGet, path, nil, "", &out); err != nil {
		return nil, mapTradingErr(err)
	}
	return api.GetTradingRiskLimits200JSONResponse(out), nil
}

func (f *Features) UpdateTradingRiskLimits(ctx context.Context, req api.UpdateTradingRiskLimitsRequestObject) (api.UpdateTradingRiskLimitsResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	var out api.TradingRiskLimits
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodPut, "/v1/trading/risk-limits", req.Body, requestIdempotencyKey(ctx), &out); err != nil {
		f.record(ctx, "trading.risk_limits.update", "failure", nil)
		return nil, mapTradingErr(err)
	}
	f.record(ctx, "trading.risk_limits.update", "success", nil)
	return api.UpdateTradingRiskLimits200JSONResponse(out), nil
}

func (f *Features) TriggerTradingKillSwitch(ctx context.Context, req api.TriggerTradingKillSwitchRequestObject) (api.TriggerTradingKillSwitchResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	// The kill switch is an emergency exit: it is never rate limited, but a real-mode trigger is announced.
	real, _ := f.tradingWriteGate(ctx, false, "kill_switch")
	var out api.TradingKillSwitchResult
	if _, err := f.Trading.ForwardJSON(ctx, http.MethodPost, "/v1/trading/kill-switch", req.Body, requestIdempotencyKey(ctx), &out); err != nil {
		f.record(ctx, "trading.kill_switch", "failure", nil)
		return nil, mapTradingErr(err)
	}
	f.record(ctx, "trading.kill_switch", "success", map[string]string{
		"closed":    strconv.Itoa(out.ClosedPositions),
		"cancelled": strconv.Itoa(out.CancelledOrders),
	})
	if real {
		f.notifyManualReal(ctx, manualRealAction{
			Verb: "kill switch", Severity: "critical",
			Detail: fmt.Sprintf("%d posisi ditutup dan %d order dibatalkan", out.ClosedPositions, out.CancelledOrders),
		})
	}
	return api.TriggerTradingKillSwitch200JSONResponse(out), nil
}

// TradingKillSwitchResetHandler serves POST /v1/trading/kill-switch/reset to clear the dual kill switch halt.
func (f *Features) TradingKillSwitchResetHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.Trading == nil {
			problem.Write(w, r, http.StatusServiceUnavailable, "trading_not_configured", "Trading engine is not configured")
			return
		}
		if r.Method != http.MethodPost {
			w.Header().Set("Allow", http.MethodPost)
			problem.Write(w, r, http.StatusMethodNotAllowed, "method_not_allowed", "Method Not Allowed")
			return
		}
		raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 4096))
		if err != nil {
			problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
			return
		}
		payload := json.RawMessage("{}")
		if len(strings.TrimSpace(string(raw))) > 0 {
			if !json.Valid(raw) {
				problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Invalid JSON payload")
				return
			}
			payload = json.RawMessage(raw)
		}
		ctx := httpctx.With(r.Context(), r, w)
		var out json.RawMessage
		if _, err := f.Trading.ForwardJSON(ctx, http.MethodPost, "/v1/trading/kill-switch/reset", payload, r.Header.Get("Idempotency-Key"), &out); err != nil {
			f.record(ctx, "trading.kill_switch.reset", "failure", nil)
			var up *tradingx.UpstreamProblem
			if errors.As(err, &up) {
				msg := up.Title
				if up.Detail != "" {
					msg = up.Detail
				}
				problem.Write(w, r, up.Status, up.Code, msg)
				return
			}
			var pe *problem.Error
			if errors.As(err, &pe) {
				problem.Write(w, r, pe.Status, pe.Code, pe.Title)
				return
			}
			problem.Write(w, r, http.StatusBadGateway, "trading_unavailable", "Trading engine is unavailable")
			return
		}
		f.record(ctx, "trading.kill_switch.reset", "success", nil)
		w.Header().Set("Cache-Control", "no-store")
		writeJSON(w, http.StatusOK, out)
	})
}

func (f *Features) CreateTradingWsTicket(ctx context.Context, _ api.CreateTradingWsTicketRequestObject) (api.CreateTradingWsTicketResponseObject, error) {
	if err := f.tradingReady(); err != nil {
		return nil, err
	}
	p, ok := auth.PrincipalFrom(ctx)
	if !ok || p.Session == nil {
		return nil, problem.ErrUnauthenticated
	}
	tok, exp, err := f.Trading.IssueTicket(p.Session.ID)
	if err != nil {
		return nil, err
	}
	return api.CreateTradingWsTicket200JSONResponse{Ticket: tok, ExpiresAt: exp}, nil
}
