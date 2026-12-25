package server

import (
	"context"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sftpx"
)

// ListForwards lists port forwards with their runtime state.
func (f *Features) ListForwards(ctx context.Context, _ api.ListForwardsRequestObject) (api.ListForwardsResponseObject, error) {
	l, err := f.Fwds.List(ctx)
	if err != nil {
		return nil, err
	}
	return api.ListForwards200JSONResponse{Items: toList(l)}, nil
}

// CreateForward stores a rule (step-up enforced by the gate: credentials are saved on the server).
func (f *Features) CreateForward(ctx context.Context, req api.CreateForwardRequestObject) (api.CreateForwardResponseObject, error) {
	b := req.Body
	spec := sftpx.ForwardSpec{ID: deref(b.Id), HostID: deref(b.HostId), Label: deref(b.Label), Type: string(b.Type), BindPort: deref(b.BindPort), DestHost: deref(b.DestHost), DestPort: deref(b.DestPort), AutoStart: deref(b.AutoStart), HTTP: deref(b.Http)}
	saved, err := f.Fwds.Save(ctx, spec, toHops(b.Hops))
	if err != nil {
		f.record(ctx, "forward.save", "failure", map[string]string{"type": spec.Type})
		return nil, problem.ErrBadRequest
	}
	f.record(ctx, "forward.save", "success", map[string]string{"type": saved.Type, "dest": saved.DestHost})
	return api.CreateForward200JSONResponse(toMap(saved)), nil
}

// DeleteForward removes a rule and stops the tunnel.
func (f *Features) DeleteForward(ctx context.Context, req api.DeleteForwardRequestObject) (api.DeleteForwardResponseObject, error) {
	if err := f.Fwds.Delete(ctx, req.Id); err != nil {
		return nil, err
	}
	f.record(ctx, "forward.delete", "success", map[string]string{"id": req.Id})
	return api.DeleteForward204Response{}, nil
}

// ForwardAction starts or stops a tunnel.
func (f *Features) ForwardAction(ctx context.Context, req api.ForwardActionRequestObject) (api.ForwardActionResponseObject, error) {
	if req.Action == "stop" {
		f.Fwds.Stop(req.Id)
		return api.ForwardAction200JSONResponse(map[string]interface{}{"state": "stopped"}), nil
	}
	if err := f.Fwds.Start(ctx, req.Id); err != nil {
		f.Log.Debug("forward start failed", "err", err)
		return nil, sftpErr(err)
	}
	f.record(ctx, "forward.start", "success", map[string]string{"id": req.Id})
	return api.ForwardAction200JSONResponse(map[string]interface{}{"state": "running"}), nil
}
