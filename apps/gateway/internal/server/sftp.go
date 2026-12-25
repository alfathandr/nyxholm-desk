package server

import (
	"context"
	"encoding/base64"
	"errors"
	"io"
	"mime"
	"path"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/httpctx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sftpx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx"
)

func sftpErr(err error) error {
	switch {
	case err == nil:
		return nil
	case errors.Is(err, sftpx.ErrNoConn):
		return problem.ErrNotFound
	case errors.Is(err, sftpx.ErrConflict):
		return problem.ErrConflict
	case errors.Is(err, sftpx.ErrTooBig):
		return problem.ErrTooLarge
	case errors.Is(err, sftpx.ErrBadPath), errors.Is(err, sftpx.ErrNotFile), errors.Is(err, sftpx.ErrBadEndpoint), errors.Is(err, sftpx.ErrBadForward):
		return problem.ErrBadRequest
	case errors.Is(err, sftpx.ErrTooMany):
		return problem.ErrUnavailable
	case sftpx.IsNotExist(err):
		return problem.ErrNotFound
	case sftpx.IsPermission(err):
		return problem.ErrForbidden
	case errors.Is(err, sshx.ErrHostKeyRejected), errors.Is(err, sshx.ErrHostKeyChanged), errors.Is(err, sshx.ErrAuthFailed), errors.Is(err, sshx.ErrBadTarget), errors.Is(err, sshx.ErrTooManyHops):
		return problem.ErrBadGateway
	}
	return problem.ErrBadGateway // the remote end failed; details stay in the debug log, never in the response
}

func (f *Features) conn(id string) (*sftpx.Conn, error) {
	c, err := f.Conns.Get(id)
	if err != nil {
		return nil, problem.ErrNotFound
	}
	return c, nil
}

// OpenSftpConnection opens a pooled SFTP connection.
func (f *Features) OpenSftpConnection(ctx context.Context, req api.OpenSftpConnectionRequestObject) (api.OpenSftpConnectionResponseObject, error) {
	c, err := f.Conns.Open(ctx, req.Body.HostId, deref(req.Body.Label), toHops(req.Body.Hops))
	if err != nil {
		f.Log.Debug("sftp open failed", "err", err)
		return nil, sftpErr(err)
	}
	return api.OpenSftpConnection200JSONResponse(map[string]interface{}{"id": c.ID, "home": c.Home}), nil
}

// CloseSftpConnection closes it.
func (f *Features) CloseSftpConnection(_ context.Context, req api.CloseSftpConnectionRequestObject) (api.CloseSftpConnectionResponseObject, error) {
	f.Conns.Close(req.Conn)
	return api.CloseSftpConnection204Response{}, nil
}

// SftpList lists a directory.
func (f *Features) SftpList(_ context.Context, req api.SftpListRequestObject) (api.SftpListResponseObject, error) {
	c, err := f.conn(req.Conn)
	if err != nil {
		return nil, err
	}
	dir, list, err := c.List(deref(req.Body.Path))
	if err != nil {
		return nil, sftpErr(err)
	}
	return api.SftpList200JSONResponse(map[string]interface{}{"path": dir, "entries": toList(list)}), nil
}

// SftpStat stats one path.
func (f *Features) SftpStat(_ context.Context, req api.SftpStatRequestObject) (api.SftpStatResponseObject, error) {
	c, err := f.conn(req.Conn)
	if err != nil {
		return nil, err
	}
	e, err := c.Stat(deref(req.Body.Path))
	if err != nil {
		return nil, sftpErr(err)
	}
	return api.SftpStat200JSONResponse(toMap(e)), nil
}

func (f *Features) auditFile(ctx context.Context, c *sftpx.Conn, op, p string, err error) {
	outcome := "success"
	if err != nil {
		outcome = "failure"
	}
	f.record(ctx, "sftp."+op, outcome, map[string]string{"host": c.Label, "path": p})
}

// SftpMkdir creates a directory.
func (f *Features) SftpMkdir(ctx context.Context, req api.SftpMkdirRequestObject) (api.SftpMkdirResponseObject, error) {
	c, err := f.conn(req.Conn)
	if err != nil {
		return nil, err
	}
	err = c.Mkdir(req.Body.Path, deref(req.Body.Parents))
	f.auditFile(ctx, c, "mkdir", req.Body.Path, err)
	if err != nil {
		return nil, sftpErr(err)
	}
	return api.SftpMkdir200JSONResponse(map[string]interface{}{"ok": true}), nil
}

// SftpRename renames or moves.
func (f *Features) SftpRename(ctx context.Context, req api.SftpRenameRequestObject) (api.SftpRenameResponseObject, error) {
	c, err := f.conn(req.Conn)
	if err != nil {
		return nil, err
	}
	err = c.Rename(req.Body.From, req.Body.To)
	f.auditFile(ctx, c, "rename", req.Body.From+" → "+req.Body.To, err)
	if err != nil {
		return nil, sftpErr(err)
	}
	return api.SftpRename200JSONResponse(map[string]interface{}{"ok": true}), nil
}

// SftpRemove deletes (recursively when asked).
func (f *Features) SftpRemove(ctx context.Context, req api.SftpRemoveRequestObject) (api.SftpRemoveResponseObject, error) {
	c, err := f.conn(req.Conn)
	if err != nil {
		return nil, err
	}
	err = c.Remove(req.Body.Path, deref(req.Body.Recursive))
	f.auditFile(ctx, c, "remove", req.Body.Path, err)
	if err != nil {
		return nil, sftpErr(err)
	}
	return api.SftpRemove200JSONResponse(map[string]interface{}{"ok": true}), nil
}

// SftpChmod changes permission bits.
func (f *Features) SftpChmod(ctx context.Context, req api.SftpChmodRequestObject) (api.SftpChmodResponseObject, error) {
	c, err := f.conn(req.Conn)
	if err != nil {
		return nil, err
	}
	err = c.Chmod(req.Body.Path, uint32(req.Body.Mode)) // #nosec G115 -- the contract bounds mode to 0..4095
	f.auditFile(ctx, c, "chmod", req.Body.Path, err)
	if err != nil {
		return nil, sftpErr(err)
	}
	return api.SftpChmod200JSONResponse(map[string]interface{}{"ok": true}), nil
}

// SftpChown changes the owner (when the server allows).
func (f *Features) SftpChown(ctx context.Context, req api.SftpChownRequestObject) (api.SftpChownResponseObject, error) {
	c, err := f.conn(req.Conn)
	if err != nil {
		return nil, err
	}
	err = c.Chown(req.Body.Path, deref(req.Body.Uid), deref(req.Body.Gid))
	f.auditFile(ctx, c, "chown", req.Body.Path, err)
	if err != nil {
		return nil, sftpErr(err)
	}
	return api.SftpChown200JSONResponse(map[string]interface{}{"ok": true}), nil
}

// SftpSymlink creates a link.
func (f *Features) SftpSymlink(ctx context.Context, req api.SftpSymlinkRequestObject) (api.SftpSymlinkResponseObject, error) {
	c, err := f.conn(req.Conn)
	if err != nil {
		return nil, err
	}
	err = c.Symlink(req.Body.Target, req.Body.Link)
	f.auditFile(ctx, c, "symlink", req.Body.Link, err)
	if err != nil {
		return nil, sftpErr(err)
	}
	return api.SftpSymlink200JSONResponse(map[string]interface{}{"ok": true}), nil
}

// SftpRead returns a text-sized file (editor) with its version stamp.
func (f *Features) SftpRead(_ context.Context, req api.SftpReadRequestObject) (api.SftpReadResponseObject, error) {
	c, err := f.conn(req.Conn)
	if err != nil {
		return nil, err
	}
	b, info, err := c.ReadFile(deref(req.Body.Path), sftpx.MaxEditBytes)
	if err != nil {
		return nil, sftpErr(err)
	}
	return api.SftpRead200JSONResponse(map[string]interface{}{"data": base64.StdEncoding.EncodeToString(b), "size": info.Size, "mtime": info.MTime}), nil
}

// SftpWrite saves an edited file with conflict detection (409 when the server's copy changed).
func (f *Features) SftpWrite(ctx context.Context, req api.SftpWriteRequestObject) (api.SftpWriteResponseObject, error) {
	c, err := f.conn(req.Conn)
	if err != nil {
		return nil, err
	}
	data, err := base64.StdEncoding.DecodeString(req.Body.Data)
	if err != nil {
		return nil, problem.ErrBadRequest
	}
	var exp *sftpx.FileInfo
	if req.Body.ExpectSize != nil && req.Body.ExpectMtime != nil {
		exp = &sftpx.FileInfo{Size: int64(*req.Body.ExpectSize), MTime: int64(*req.Body.ExpectMtime)}
	}
	info, err := c.WriteFile(req.Body.Path, data, exp)
	f.auditFile(ctx, c, "write", req.Body.Path, err)
	if err != nil {
		return nil, sftpErr(err)
	}
	return api.SftpWrite200JSONResponse(map[string]interface{}{"size": info.Size, "mtime": info.MTime}), nil
}

// SftpUpload stores one chunk of a resumable upload.
func (f *Features) SftpUpload(ctx context.Context, req api.SftpUploadRequestObject) (api.SftpUploadResponseObject, error) {
	c, err := f.conn(req.Conn)
	if err != nil {
		return nil, err
	}
	data, err := io.ReadAll(io.LimitReader(req.Body, sftpx.MaxChunk+1))
	if err != nil {
		return nil, problem.ErrBadRequest
	}
	next, err := c.WriteChunk(req.Params.Path, int64(req.Params.Offset), data)
	if err != nil {
		return nil, sftpErr(err)
	}
	if len(data) == 0 {
		f.auditFile(ctx, c, "upload", req.Params.Path, nil)
	}
	return api.SftpUpload200JSONResponse(map[string]interface{}{"offset": next}), nil
}

func disposition(name string) *string {
	v := mime.FormatMediaType("attachment", map[string]string{"filename": name})
	return &v
}

// SftpDownload streams a file (optionally from an offset).
func (f *Features) SftpDownload(ctx context.Context, req api.SftpDownloadRequestObject) (api.SftpDownloadResponseObject, error) {
	c, err := f.conn(req.Conn)
	if err != nil {
		return nil, err
	}
	size, _, err := c.Size(req.Params.Path)
	if err != nil {
		return nil, sftpErr(err)
	}
	off := int64(deref(req.Params.Offset))
	if off > size {
		return nil, problem.ErrBadRequest
	}
	pr, pw := io.Pipe()
	go func() {
		_, derr := c.Download(req.Params.Path, off, pw)
		_ = pw.CloseWithError(derr)
	}()
	f.auditFile(ctx, c, "download", req.Params.Path, nil)
	return api.SftpDownload200ApplicationoctetStreamResponse{Body: pr, ContentLength: size - off, Headers: api.SftpDownload200ResponseHeaders{ContentDisposition: disposition(path.Base(req.Params.Path))}}, nil
}

// SftpZip streams a directory as a zip.
func (f *Features) SftpZip(ctx context.Context, req api.SftpZipRequestObject) (api.SftpZipResponseObject, error) {
	c, err := f.conn(req.Conn)
	if err != nil {
		return nil, err
	}
	st, err := c.Stat(req.Params.Path)
	if err != nil {
		return nil, sftpErr(err)
	}
	if !st.IsDir {
		return nil, problem.ErrBadRequest
	}
	pr, pw := io.Pipe()
	go func() { _ = pw.CloseWithError(c.Zip(req.Params.Path, pw)) }()
	f.auditFile(ctx, c, "zip", req.Params.Path, nil)
	return api.SftpZip200ApplicationoctetStreamResponse{Body: pr, Headers: api.SftpZip200ResponseHeaders{ContentDisposition: disposition(path.Base(st.Path) + ".zip")}}, nil
}

func endpoint(e api.SftpEndpoint) sftpx.Endpoint {
	return sftpx.Endpoint{Kind: string(e.Kind), ConnID: deref(e.ConnId), Path: e.Path}
}

// ListSftpTransfers returns the queue.
func (f *Features) ListSftpTransfers(_ context.Context, _ api.ListSftpTransfersRequestObject) (api.ListSftpTransfersResponseObject, error) {
	return api.ListSftpTransfers200JSONResponse{Items: toList(f.Xfer.Snapshot())}, nil
}

// CreateSftpTransfer queues a server-side transfer.
func (f *Features) CreateSftpTransfer(ctx context.Context, req api.CreateSftpTransferRequestObject) (api.CreateSftpTransferResponseObject, error) {
	t, err := f.Xfer.Add(endpoint(req.Body.Src), endpoint(req.Body.Dst))
	if err != nil {
		return nil, sftpErr(err)
	}
	f.record(ctx, "sftp.transfer", "success", map[string]string{"src": req.Body.Src.Path, "dst": req.Body.Dst.Path})
	return api.CreateSftpTransfer200JSONResponse(map[string]interface{}{"id": t.ID}), nil
}

// PatchSftpTransfer pauses, resumes or cancels.
func (f *Features) PatchSftpTransfer(_ context.Context, req api.PatchSftpTransferRequestObject) (api.PatchSftpTransferResponseObject, error) {
	var ok bool
	switch req.Body.Action {
	case "pause":
		ok = f.Xfer.Pause(req.Id)
	case "resume":
		ok = f.Xfer.Resume(req.Id)
	case "cancel":
		ok = f.Xfer.Cancel(req.Id)
	}
	if !ok {
		return nil, problem.ErrNotFound
	}
	return api.PatchSftpTransfer200JSONResponse(map[string]interface{}{"ok": true}), nil
}

// DeleteSftpTransfer forgets a finished transfer.
func (f *Features) DeleteSftpTransfer(_ context.Context, req api.DeleteSftpTransferRequestObject) (api.DeleteSftpTransferResponseObject, error) {
	if !f.Xfer.Remove(req.Id) {
		return nil, problem.ErrNotFound
	}
	return api.DeleteSftpTransfer204Response{}, nil
}

// PutSftpSettings sets the number of parallel transfers.
func (f *Features) PutSftpSettings(_ context.Context, req api.PutSftpSettingsRequestObject) (api.PutSftpSettingsResponseObject, error) {
	f.Xfer.SetParallel(req.Body.Parallel)
	return api.PutSftpSettings200JSONResponse(map[string]interface{}{"parallel": req.Body.Parallel}), nil
}

// SftpSyncPlan is the dry run.
func (f *Features) SftpSyncPlan(ctx context.Context, req api.SftpSyncPlanRequestObject) (api.SftpSyncPlanResponseObject, error) {
	plan, err := f.Xfer.Plan(ctx, endpoint(req.Body.Src), endpoint(req.Body.Dst), deref(req.Body.DeleteExtra))
	if err != nil {
		return nil, sftpErr(err)
	}
	return api.SftpSyncPlan200JSONResponse{Items: toList(plan)}, nil
}

// SftpSyncRun executes a sync; deletions require step-up and an explicit deleteExtra flag.
func (f *Features) SftpSyncRun(ctx context.Context, req api.SftpSyncRunRequestObject) (api.SftpSyncRunResponseObject, error) {
	src, dst := endpoint(req.Body.Src), endpoint(req.Body.Dst)
	del := deref(req.Body.DeleteExtra)
	if del {
		if err := f.Auth.RequireOperationStepUp(ctx, httpctx.Request(ctx)); err != nil {
			return nil, err
		}
	}
	plan, err := f.Xfer.Plan(ctx, src, dst, del)
	if err != nil {
		return nil, sftpErr(err)
	}
	ts, err := f.Xfer.CopyPlanned(src, dst, plan)
	if err != nil {
		return nil, sftpErr(err)
	}
	deleted := 0
	if del {
		deleted, err = f.Xfer.ApplyDeletes(dst, plan)
		if err != nil {
			return nil, sftpErr(err)
		}
	}
	f.record(ctx, "sftp.sync", "success", map[string]string{"src": src.Path, "dst": dst.Path, "queued": itoa(len(ts)), "deleted": itoa(deleted)})
	return api.SftpSyncRun200JSONResponse(map[string]interface{}{"queued": len(ts), "deleted": deleted}), nil
}

// SftpR2List lists R2 objects under files/.
func (f *Features) SftpR2List(ctx context.Context, req api.SftpR2ListRequestObject) (api.SftpR2ListResponseObject, error) {
	l, err := f.Xfer.ListR2(ctx, deref(req.Body.Path))
	if err != nil {
		return nil, sftpErr(err)
	}
	return api.SftpR2List200JSONResponse{Items: toList(l)}, nil
}
