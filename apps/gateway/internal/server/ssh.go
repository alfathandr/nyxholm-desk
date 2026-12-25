package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store/db"
)

func deref[T any](p *T) T {
	var z T
	if p == nil {
		return z
	}
	return *p
}

func toHops(in []api.SshHop) []sshx.Hop {
	out := make([]sshx.Hop, len(in))
	for i, h := range in {
		out[i] = sshx.Hop{
			Address: h.Address, Port: deref(h.Port), User: h.User,
			KnownFingerprints: deref(h.KnownFingerprints),
			Auth:              sshx.Auth{Password: deref(h.Password), PrivateKey: deref(h.PrivateKey), Passphrase: deref(h.Passphrase), Certificate: deref(h.Certificate)},
		}
	}
	return out
}

// CreateSshTicket issues a one-time WebSocket ticket bound to the caller's session.
func (f *Features) CreateSshTicket(ctx context.Context, _ api.CreateSshTicketRequestObject) (api.CreateSshTicketResponseObject, error) {
	p, ok := auth.PrincipalFrom(ctx)
	if !ok || p.Session == nil {
		return nil, problem.ErrUnauthenticated
	}
	t, exp := f.SSH.IssueTicket(p.Session.ID)
	return api.CreateSshTicket200JSONResponse{Ticket: t, ExpiresAt: exp}, nil
}

// TestSshConnection runs the DNS/TCP/host key/auth checks (SSH-06).
func (f *Features) TestSshConnection(ctx context.Context, req api.TestSshConnectionRequestObject) (api.TestSshConnectionResponseObject, error) {
	r := f.SSH.Test(ctx, toHops(req.Body.Hops))
	out := api.TestSshConnection200JSONResponse{
		Dns: api.SshTestResultDns(r.DNS), Tcp: api.SshTestResultTcp(r.TCP), HostKey: api.SshTestResultHostKey(r.HostKey), Auth: api.SshTestResultAuth(r.Auth),
	}
	if r.Fingerprint != "" {
		out.Fingerprint, out.KeyType = &r.Fingerprint, &r.KeyType
	}
	if r.Error != "" {
		out.Error = &r.Error
	}
	ms := int(r.LatencyMS)
	out.LatencyMs = &ms
	return out, nil
}

// InstallSshKey appends a public key to a host's authorized_keys (SSH-13). Step-up is enforced by the gate.
func (f *Features) InstallSshKey(ctx context.Context, req api.InstallSshKeyRequestObject) (api.InstallSshKeyResponseObject, error) {
	res, err := f.SSH.InstallKey(ctx, toHops(req.Body.Hops), req.Body.PublicKey)
	target := req.Body.Hops[len(req.Body.Hops)-1].Address
	if err != nil {
		f.record(ctx, "ssh.install_key", "failure", map[string]string{"host": target, "error": err.Error()})
		return nil, problem.ErrBadRequest
	}
	f.record(ctx, "ssh.install_key", "success", map[string]string{"host": target, "result": res})
	return api.InstallSshKey200JSONResponse{Result: api.InstallSshKey200JSONResponseBodyResult(res)}, nil
}

// RunSshSnippet runs a command on several hosts in parallel.
func (f *Features) RunSshSnippet(ctx context.Context, req api.RunSshSnippetRequestObject) (api.RunSshSnippetResponseObject, error) {
	res := make([]api.SshRunResult, len(req.Body.Targets))
	var wg sync.WaitGroup
	sem := make(chan struct{}, 5)
	for i, t := range req.Body.Targets {
		wg.Add(1)
		go func() {
			defer wg.Done()
			sem <- struct{}{}
			defer func() { <-sem }()
			r := f.SSH.Exec(ctx, toHops(t.Hops), req.Body.Command, "", 60*time.Second)
			out := api.SshRunResult{HostId: t.HostId, Output: r.Output, ExitCode: r.ExitCode}
			if r.Error != "" {
				e := r.Error
				out.Error = &e
			}
			if r.Truncated {
				tr := true
				out.Truncated = &tr
			}
			res[i] = out
		}()
	}
	wg.Wait()
	f.record(ctx, "ssh.run", "success", map[string]string{"hosts": strconv.Itoa(len(res))})
	return api.RunSshSnippet200JSONResponse{Results: res}, nil
}

// ListSshSessions lists live terminals.
func (f *Features) ListSshSessions(_ context.Context, _ api.ListSshSessionsRequestObject) (api.ListSshSessionsResponseObject, error) {
	live := f.SSH.List()
	items := make([]api.SshSession, 0, len(live))
	for _, s := range live {
		it := api.SshSession{Id: s.ID, HostId: s.HostID, Address: s.Address, User: s.User, StartedAt: s.Started, Attached: s.Attached()}
		if s.Label != "" {
			l := s.Label
			it.Label = &l
		}
		if s.Method != "" {
			m := s.Method
			it.Method = &m
		}
		items = append(items, it)
	}
	return api.ListSshSessions200JSONResponse{Items: items}, nil
}

// DeleteSshSession closes a terminal.
func (f *Features) DeleteSshSession(_ context.Context, req api.DeleteSshSessionRequestObject) (api.DeleteSshSessionResponseObject, error) {
	if !f.SSH.Kill(req.Id) {
		return nil, problem.ErrNotFound
	}
	return api.DeleteSshSession204Response{}, nil
}

// ListSshLogs returns connection history, newest first.
func (f *Features) ListSshLogs(ctx context.Context, req api.ListSshLogsRequestObject) (api.ListSshLogsResponseObject, error) {
	limit := int64(50)
	if req.Params.Limit != nil {
		limit = int64(*req.Params.Limit)
	}
	p := db.ListSSHLogParams{PageLimit: limit + 1, HostID: deref(req.Params.HostId)}
	if req.Params.Result != nil {
		p.Result = string(*req.Params.Result)
	}
	if req.Params.Cursor != nil {
		at, id, ok := decodeCursor(*req.Params.Cursor)
		if !ok {
			return nil, problem.ErrBadRequest
		}
		p.CursorAt, p.CursorID = at, id
	}
	rows, err := f.St.ListSSHLog(ctx, p)
	if err != nil {
		return nil, err
	}
	var next *string
	if int64(len(rows)) > limit {
		rows = rows[:limit]
		c := encodeCursor(rows[len(rows)-1].StartedAt, rows[len(rows)-1].ID)
		next = &c
	}
	items := make([]api.SshLogEntry, 0, len(rows))
	for _, r := range rows {
		dur := int(r.EndedAt - r.StartedAt)
		it := api.SshLogEntry{
			Id: r.ID, Address: r.Address, StartedAt: time.Unix(r.StartedAt, 0).UTC(), EndedAt: time.Unix(r.EndedAt, 0).UTC(),
			DurationSec: &dur, Result: api.SshLogEntryResult(r.Result),
		}
		opt := func(s string) *string {
			if s == "" {
				return nil
			}
			return &s
		}
		it.HostId, it.Label, it.User, it.Method, it.Source, it.Error = opt(r.HostID), opt(r.Label), opt(r.Username), opt(r.Method), opt(r.Source), opt(r.Error)
		if r.RecordingKey != "" {
			t := true
			it.HasRecording = &t
		}
		items = append(items, it)
	}
	return api.ListSshLogs200JSONResponse{Items: items, NextCursor: next}, nil
}

// GetSshRecording returns a decrypted asciicast (step-up enforced by the gate).
func (f *Features) GetSshRecording(ctx context.Context, req api.GetSshRecordingRequestObject) (api.GetSshRecordingResponseObject, error) {
	row, err := f.St.GetSSHLog(ctx, req.Id)
	if err != nil || row.RecordingKey == "" || f.SSH.Recordings == nil {
		return nil, problem.ErrNotFound
	}
	blob, err := f.SSH.Recordings.Get(ctx, row.RecordingKey)
	if err != nil {
		return nil, problem.ErrNotFound
	}
	plain, err := f.SSH.Env.Open(blob, []byte(row.RecordingKey))
	if err != nil {
		return nil, err
	}
	f.record(ctx, "ssh.recording_viewed", "success", map[string]string{"id": req.Id})
	return api.GetSshRecording200TextResponse(plain), nil
}

// LogSSH persists a finished connection and mirrors a minimal event into the audit stream, which is what
// reaches Drive and R2 (the full history stays in SQLite for 90 days).
func (f *Features) LogSSH(ctx context.Context, e sshx.LogEntry) {
	// Koneksi selesai karena request/WebSocket ditutup: konteksnya sudah dibatalkan, tetapi riwayat tetap harus tercatat.
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer cancel()
	err := f.St.InsertSSHLog(ctx, db.InsertSSHLogParams{
		ID: e.ID, HostID: e.HostID, Label: e.Label, Address: e.Address, Username: e.User, Method: e.Method, Source: e.Source,
		StartedAt: e.StartedAt.Unix(), EndedAt: e.EndedAt.Unix(), Result: e.Result, Error: e.Error, RecordingKey: e.Recording,
	})
	if err != nil {
		f.Log.Error("ssh log insert failed", "err", err.Error())
		return
	}
	outcome := "success"
	if e.Result != "ok" {
		outcome = "failure"
	}
	f.Audit.Record(ctx, audit.Entry{Action: "ssh.connection", Outcome: outcome, IP: e.Source, Detail: map[string]string{"host": e.Address, "user": e.User, "method": e.Method, "error": e.Error}})
}

// GenerateSshKey creates a key pair without storing it.
func (f *Features) GenerateSshKey(_ context.Context, req api.GenerateSshKeyRequestObject) (api.GenerateSshKeyResponseObject, error) {
	kind := ""
	if req.Body.Type != nil {
		kind = string(*req.Body.Type)
	}
	priv, info, err := sshx.GenerateKey(kind, deref(req.Body.Passphrase), deref(req.Body.Comment))
	if err != nil {
		return nil, problem.ErrBadRequest
	}
	return api.GenerateSshKey200JSONResponse{PrivateKey: priv, PublicKey: info.PublicKey, Fingerprint: info.Fingerprint, KeyType: info.Type}, nil
}

// InspectSshKey derives public key and fingerprint from a private key.
func (f *Features) InspectSshKey(_ context.Context, req api.InspectSshKeyRequestObject) (api.InspectSshKeyResponseObject, error) {
	priv := req.Body.PrivateKey
	converted := ""
	if sshx.IsPPK(priv) { // PuTTY file: convert to OpenSSH first (SSH-11)
		pemText, err := sshx.ConvertPPK(priv, deref(req.Body.Passphrase))
		switch {
		case errors.Is(err, sshx.ErrPPKPassphrase) && deref(req.Body.Passphrase) == "":
			return api.InspectSshKey200JSONResponse{NeedsPassphrase: true}, nil
		case err != nil:
			return nil, problem.ErrBadRequest
		}
		priv, converted = pemText, pemText
	}
	info, err := sshx.InspectKey(priv, deref(req.Body.Passphrase))
	if err != nil {
		return nil, problem.ErrBadRequest
	}
	out := api.InspectSshKey200JSONResponse{NeedsPassphrase: info.NeedsPassphrase}
	if converted != "" {
		out.PrivateKey = &converted
	}
	if !info.NeedsPassphrase {
		out.KeyType, out.PublicKey, out.Fingerprint = &info.Type, &info.PublicKey, &info.Fingerprint
	}
	return out, nil
}

// SnippetStream is POST /v1/ssh/snippets/stream (Server-Sent Events): runs a command on several hosts (5 at a time) and streams each
// host's output as it arrives (SSH-61). Events: chunk {hostId,text}, result {hostId,exitCode,error,truncated}, done {}.
func (f *Features) SnippetStream() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rd := http.MaxBytesReader(w, r.Body, 256<<10)
		var body api.RunSshSnippetJSONRequestBody
		if json.NewDecoder(rd).Decode(&body) != nil || strings.TrimSpace(body.Command) == "" || len(body.Targets) == 0 || len(body.Targets) > 50 {
			problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Bad Request")
			return
		}
		rc := http.NewResponseController(w)
		w.Header().Set("Content-Type", "text/event-stream")
		w.Header().Set("Cache-Control", "no-store, no-transform")
		w.WriteHeader(http.StatusOK)
		var mu sync.Mutex
		send := func(ev string, v any) {
			b, _ := json.Marshal(v)
			mu.Lock()
			defer mu.Unlock()
			_, _ = fmt.Fprintf(w, "event: %s\ndata: %s\n\n", ev, b)
			_ = rc.Flush()
		}
		var wg sync.WaitGroup
		sem := make(chan struct{}, 5)
		for _, t := range body.Targets {
			wg.Add(1)
			go func() {
				defer wg.Done()
				sem <- struct{}{}
				defer func() { <-sem }()
				res := f.SSH.ExecStream(r.Context(), toHops(t.Hops), body.Command, "", 5*time.Minute, func(s string) { send("chunk", map[string]string{"hostId": t.HostId, "text": s}) })
				send("result", map[string]any{"hostId": t.HostId, "exitCode": res.ExitCode, "error": res.Error, "truncated": res.Truncated})
			}()
		}
		wg.Wait()
		f.record(r.Context(), "ssh.run", "success", map[string]string{"hosts": strconv.Itoa(len(body.Targets))})
		send("done", map[string]any{})
	})
}
