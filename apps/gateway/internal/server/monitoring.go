package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/api"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/monitor"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/problem"
)

// toMap converts any JSON-able value into the free-form object the contract returns.
func toMap(v any) map[string]interface{} {
	b, _ := json.Marshal(v)
	var m map[string]interface{}
	_ = json.Unmarshal(b, &m)
	if m == nil {
		m = map[string]interface{}{}
	}
	return m
}

func toList[T any](in []T) []map[string]interface{} {
	out := make([]map[string]interface{}, 0, len(in))
	for _, x := range in {
		out = append(out, toMap(x))
	}
	return out
}

func monErr(err error) error {
	switch {
	case errors.Is(err, monitor.ErrNotFound):
		return problem.ErrNotFound
	case errors.Is(err, monitor.ErrNeedsKnownKey), errors.Is(err, monitor.ErrInvalidAction), errors.Is(err, monitor.ErrBadURL):
		return problem.ErrBadRequest
	}
	return err
}

func thresholdsFrom(m *map[string]interface{}) monitor.Thresholds {
	var t monitor.Thresholds
	if m != nil {
		b, _ := json.Marshal(*m)
		_ = json.Unmarshal(b, &t)
	}
	return t
}

// ListMonitorHosts lists monitored hosts, problems first.
func (f *Features) ListMonitorHosts(ctx context.Context, _ api.ListMonitorHostsRequestObject) (api.ListMonitorHostsResponseObject, error) {
	list, err := f.Mon.List(ctx)
	if err != nil {
		return nil, err
	}
	return api.ListMonitorHosts200JSONResponse{Items: toList(list)}, nil
}

// GetMonitorHost returns one host's status.
func (f *Features) GetMonitorHost(ctx context.Context, req api.GetMonitorHostRequestObject) (api.GetMonitorHostResponseObject, error) {
	h, err := f.Mon.Get(ctx, req.Id)
	if err != nil {
		return nil, monErr(err)
	}
	return api.GetMonitorHost200JSONResponse(toMap(h)), nil
}

// PutMonitorHost enables monitoring (credentials sealed; step-up enforced by the gate).
func (f *Features) PutMonitorHost(ctx context.Context, req api.PutMonitorHostRequestObject) (api.PutMonitorHostResponseObject, error) {
	b := req.Body
	hops := make([]monitor.StoredHop, len(b.Hops))
	for i, h := range toHops(b.Hops) {
		hops[i] = monitor.StoredHop{Address: h.Address, Port: h.Port, User: h.User, Password: h.Auth.Password, PrivateKey: h.Auth.PrivateKey, Passphrase: h.Auth.Passphrase, Certificate: h.Auth.Certificate, Known: h.KnownFingerprints}
	}
	cfg := monitor.Config{HostID: req.Id, Label: b.Label, Address: b.Address, Hops: hops, Thresholds: thresholdsFrom(b.Thresholds), SSLDomains: deref(b.SslDomains)}
	if err := f.Mon.Register(ctx, cfg); err != nil {
		f.record(ctx, "monitor.enable", "failure", map[string]string{"host": b.Address})
		return nil, monErr(err)
	}
	f.record(ctx, "monitor.enable", "success", map[string]string{"host": b.Address})
	return api.PutMonitorHost200JSONResponse(map[string]interface{}{"hostId": req.Id}), nil
}

// DeleteMonitorHost disables monitoring and forgets the stored credentials.
func (f *Features) DeleteMonitorHost(ctx context.Context, req api.DeleteMonitorHostRequestObject) (api.DeleteMonitorHostResponseObject, error) {
	if err := f.Mon.Unregister(ctx, req.Id); err != nil {
		return nil, err
	}
	f.record(ctx, "monitor.disable", "success", map[string]string{"host": req.Id})
	return api.DeleteMonitorHost204Response{}, nil
}

// GetMonitorMetrics returns history for charts.
func (f *Features) GetMonitorMetrics(ctx context.Context, req api.GetMonitorMetricsRequestObject) (api.GetMonitorMetricsResponseObject, error) {
	rng := ""
	if req.Params.Range != nil {
		rng = string(*req.Params.Range)
	}
	s, err := f.Mon.Metrics(ctx, req.Id, rng)
	if err != nil {
		return nil, monErr(err)
	}
	return api.GetMonitorMetrics200JSONResponse{Items: toList(s)}, nil
}

// ListMonitorServices returns the systemd units from the latest collection.
func (f *Features) ListMonitorServices(ctx context.Context, req api.ListMonitorServicesRequestObject) (api.ListMonitorServicesResponseObject, error) {
	s, err := f.Mon.Services(ctx, req.Id)
	if err != nil {
		return nil, monErr(err)
	}
	return api.ListMonitorServices200JSONResponse{Items: toList(s)}, nil
}

// ListMonitorContainers returns the Docker snapshot.
func (f *Features) ListMonitorContainers(ctx context.Context, req api.ListMonitorContainersRequestObject) (api.ListMonitorContainersResponseObject, error) {
	c, err := f.Mon.Containers(ctx, req.Id)
	if err != nil {
		return nil, monErr(err)
	}
	return api.ListMonitorContainers200JSONResponse{Items: toList(c)}, nil
}

func (f *Features) runAction(ctx context.Context, host, kind, name, verb string, build func(string, string) (string, error)) (map[string]interface{}, error) {
	cmd, err := build(name, verb)
	if err != nil {
		return nil, problem.ErrBadRequest
	}
	res, err := f.Mon.Run(ctx, host, cmd)
	if err != nil {
		f.record(ctx, "monitor.action", "failure", map[string]string{"host": host, "kind": kind, "name": name, "action": verb})
		return nil, monErr(err)
	}
	outcome := "success"
	if !res.OK {
		outcome = "failure"
	}
	f.record(ctx, "monitor.action", outcome, map[string]string{"host": host, "kind": kind, "name": name, "action": verb})
	return toMap(res), nil
}

// RunServiceAction runs a systemd verb (step-up enforced by the gate, audited).
func (f *Features) RunServiceAction(ctx context.Context, req api.RunServiceActionRequestObject) (api.RunServiceActionResponseObject, error) {
	m, err := f.runAction(ctx, req.Id, "service", req.Name, string(req.Action), monitor.ServiceCommand)
	if err != nil {
		return nil, err
	}
	return api.RunServiceAction200JSONResponse(m), nil
}

// RunContainerAction runs a Docker verb.
func (f *Features) RunContainerAction(ctx context.Context, req api.RunContainerActionRequestObject) (api.RunContainerActionResponseObject, error) {
	m, err := f.runAction(ctx, req.Id, "container", req.Cid, string(req.Action), monitor.ContainerCommand)
	if err != nil {
		return nil, err
	}
	return api.RunContainerAction200JSONResponse(m), nil
}

// GetMonitorLogs returns a bounded tail of journal or container logs.
func (f *Features) GetMonitorLogs(ctx context.Context, req api.GetMonitorLogsRequestObject) (api.GetMonitorLogsResponseObject, error) {
	lines := 200
	if req.Params.Lines != nil {
		lines = *req.Params.Lines
	}
	cmd, err := monitor.LogsCommand(string(req.Params.Kind), req.Params.Name, lines)
	if err != nil {
		return nil, problem.ErrBadRequest
	}
	res, err := f.Mon.Run(ctx, req.Id, cmd)
	if err != nil {
		return nil, monErr(err)
	}
	return api.GetMonitorLogs200JSONResponse(toMap(res)), nil
}

// PutMonitorAlerts updates thresholds and SSL domains.
func (f *Features) PutMonitorAlerts(ctx context.Context, req api.PutMonitorAlertsRequestObject) (api.PutMonitorAlertsResponseObject, error) {
	if err := f.Mon.SetThresholds(ctx, req.Id, thresholdsFrom(req.Body.Thresholds), deref(req.Body.SslDomains)); err != nil {
		return nil, monErr(err)
	}
	return api.PutMonitorAlerts200JSONResponse(map[string]interface{}{"ok": true}), nil
}

func uptimeFrom(b *api.UptimeMonitorRequest, id string) monitor.UptimeConfig {
	c := monitor.UptimeConfig{ID: id, Name: b.Name, URL: b.Url, Keyword: deref(b.Keyword), HostID: deref(b.HostId), TimeoutSec: deref(b.TimeoutSec), Headers: deref(b.Headers), ExpectStatus: deref(b.ExpectStatus), Enabled: true}
	if b.Enabled != nil {
		c.Enabled = *b.Enabled
	}
	if b.Method != nil {
		c.Method = string(*b.Method)
	}
	if b.IntervalMin != nil {
		c.IntervalMin = int(*b.IntervalMin)
	}
	if b.KeywordMode != nil {
		c.KeywordMode = string(*b.KeywordMode)
	}
	return c
}

// ListUptimeMonitors lists website monitors with statistics.
func (f *Features) ListUptimeMonitors(ctx context.Context, _ api.ListUptimeMonitorsRequestObject) (api.ListUptimeMonitorsResponseObject, error) {
	l, err := f.Up.List(ctx)
	if err != nil {
		return nil, err
	}
	return api.ListUptimeMonitors200JSONResponse{Items: toList(l)}, nil
}

// CreateUptimeMonitor adds a monitor.
func (f *Features) CreateUptimeMonitor(ctx context.Context, req api.CreateUptimeMonitorRequestObject) (api.CreateUptimeMonitorResponseObject, error) {
	c, err := f.Up.Save(ctx, uptimeFrom(req.Body, ""))
	if err != nil {
		return nil, monErr(err)
	}
	return api.CreateUptimeMonitor200JSONResponse(toMap(c)), nil
}

// UpdateUptimeMonitor changes a monitor.
func (f *Features) UpdateUptimeMonitor(ctx context.Context, req api.UpdateUptimeMonitorRequestObject) (api.UpdateUptimeMonitorResponseObject, error) {
	c, err := f.Up.Save(ctx, uptimeFrom(req.Body, req.Id))
	if err != nil {
		return nil, monErr(err)
	}
	return api.UpdateUptimeMonitor200JSONResponse(toMap(c)), nil
}

// DeleteUptimeMonitor removes a monitor.
func (f *Features) DeleteUptimeMonitor(ctx context.Context, req api.DeleteUptimeMonitorRequestObject) (api.DeleteUptimeMonitorResponseObject, error) {
	if err := f.Up.Delete(ctx, req.Id); err != nil {
		return nil, err
	}
	return api.DeleteUptimeMonitor204Response{}, nil
}

// ListUptimeChecks returns raw checks for charts.
func (f *Features) ListUptimeChecks(ctx context.Context, req api.ListUptimeChecksRequestObject) (api.ListUptimeChecksResponseObject, error) {
	rng := ""
	if req.Params.Range != nil {
		rng = string(*req.Params.Range)
	}
	c, err := f.Up.Checks(ctx, req.Id, rng)
	if err != nil {
		return nil, err
	}
	return api.ListUptimeChecks200JSONResponse{Items: toList(c)}, nil
}

// ListUptimeIncidents returns outages.
func (f *Features) ListUptimeIncidents(ctx context.Context, req api.ListUptimeIncidentsRequestObject) (api.ListUptimeIncidentsResponseObject, error) {
	i, err := f.Up.Incidents(ctx, deref(req.Params.MonitorId), 100)
	if err != nil {
		return nil, err
	}
	return api.ListUptimeIncidents200JSONResponse{Items: toList(i)}, nil
}

// ListDomainExpiry lists tracked domains.
func (f *Features) ListDomainExpiry(ctx context.Context, _ api.ListDomainExpiryRequestObject) (api.ListDomainExpiryResponseObject, error) {
	l, err := f.Dom.List(ctx)
	if err != nil {
		return nil, err
	}
	return api.ListDomainExpiry200JSONResponse{Items: toList(l)}, nil
}

// AddDomain tracks a domain.
func (f *Features) AddDomain(ctx context.Context, req api.AddDomainRequestObject) (api.AddDomainResponseObject, error) {
	if !monitor.ValidDomain(strings.ToLower(strings.TrimSpace(req.Body.Domain))) {
		return nil, problem.ErrBadRequest
	}
	if err := f.Dom.Add(ctx, req.Body.Domain); err != nil {
		f.Log.Debug("domain add", "err", err)
	}
	l, err := f.Dom.List(ctx)
	if err != nil {
		return nil, err
	}
	return api.AddDomain200JSONResponse{Items: toList(l)}, nil
}

// DeleteDomain stops tracking a domain.
func (f *Features) DeleteDomain(ctx context.Context, req api.DeleteDomainRequestObject) (api.DeleteDomainResponseObject, error) {
	if err := f.Dom.Remove(ctx, strings.ToLower(req.Domain)); err != nil {
		return nil, err
	}
	return api.DeleteDomain204Response{}, nil
}

func backupFrom(b *api.BackupSourceRequest, id string) monitor.BackupSource {
	s := monitor.BackupSource{ID: id, Name: b.Name, Prefix: b.Prefix, HostID: deref(b.HostId), MinSize: int64(deref(b.MinSize)), Tolerance: deref(b.ToleranceMin), Validate: deref(b.Validate)}
	if b.Schedule != nil {
		s.Schedule = string(*b.Schedule)
	}
	return s
}

// ListBackupSources evaluates and lists backup sources.
func (f *Features) ListBackupSources(ctx context.Context, _ api.ListBackupSourcesRequestObject) (api.ListBackupSourcesResponseObject, error) {
	if f.Bak == nil {
		return api.ListBackupSources200JSONResponse{Items: []map[string]interface{}{}}, nil
	}
	l, err := f.Bak.Check(ctx)
	if err != nil {
		return nil, err
	}
	return api.ListBackupSources200JSONResponse{Items: toList(l)}, nil
}

// CreateBackupSource adds a source.
func (f *Features) CreateBackupSource(ctx context.Context, req api.CreateBackupSourceRequestObject) (api.CreateBackupSourceResponseObject, error) {
	if f.Bak == nil {
		return nil, problem.ErrBadRequest
	}
	s, err := f.Bak.Save(ctx, backupFrom(req.Body, ""))
	if err != nil {
		return nil, problem.ErrBadRequest
	}
	return api.CreateBackupSource200JSONResponse(toMap(s)), nil
}

// UpdateBackupSource changes a source.
func (f *Features) UpdateBackupSource(ctx context.Context, req api.UpdateBackupSourceRequestObject) (api.UpdateBackupSourceResponseObject, error) {
	if f.Bak == nil {
		return nil, problem.ErrBadRequest
	}
	s, err := f.Bak.Save(ctx, backupFrom(req.Body, req.Id))
	if err != nil {
		return nil, problem.ErrBadRequest
	}
	return api.UpdateBackupSource200JSONResponse(toMap(s)), nil
}

// DeleteBackupSource removes a source.
func (f *Features) DeleteBackupSource(ctx context.Context, req api.DeleteBackupSourceRequestObject) (api.DeleteBackupSourceResponseObject, error) {
	if f.Bak == nil {
		return nil, problem.ErrBadRequest
	}
	if err := f.Bak.Delete(ctx, req.Id); err != nil {
		return nil, err
	}
	return api.DeleteBackupSource204Response{}, nil
}

// GetPushKey returns the VAPID public key.
func (f *Features) GetPushKey(ctx context.Context, _ api.GetPushKeyRequestObject) (api.GetPushKeyResponseObject, error) {
	k, err := f.Notif.PublicKey(ctx)
	if err != nil {
		return nil, err
	}
	return api.GetPushKey200JSONResponse{Key: k}, nil
}

// PushSubscribe stores a Web Push subscription.
func (f *Features) PushSubscribe(ctx context.Context, req api.PushSubscribeRequestObject) (api.PushSubscribeResponseObject, error) {
	if !strings.HasPrefix(req.Body.Endpoint, "https://") {
		return nil, problem.ErrBadRequest
	}
	if err := f.Notif.Subscribe(ctx, req.Body.Endpoint, req.Body.Keys.P256dh, req.Body.Keys.Auth); err != nil {
		return nil, err
	}
	return api.PushSubscribe204Response{}, nil
}

// PushUnsubscribe removes a subscription.
func (f *Features) PushUnsubscribe(ctx context.Context, req api.PushUnsubscribeRequestObject) (api.PushUnsubscribeResponseObject, error) {
	if err := f.Notif.Unsubscribe(ctx, req.Body.Endpoint); err != nil {
		return nil, err
	}
	return api.PushUnsubscribe204Response{}, nil
}

// ListNotifications returns the notification center feed.
func (f *Features) ListNotifications(ctx context.Context, req api.ListNotificationsRequestObject) (api.ListNotificationsResponseObject, error) {
	limit := 50
	if req.Params.Limit != nil {
		limit = int(*req.Params.Limit)
	}
	items, unread, err := f.Notif.List(ctx, limit, deref(req.Params.Unread))
	if err != nil {
		return nil, err
	}
	return api.ListNotifications200JSONResponse{Items: toList(items), Unread: &unread}, nil
}

// MarkNotificationsRead marks one or all notifications read.
func (f *Features) MarkNotificationsRead(ctx context.Context, req api.MarkNotificationsReadRequestObject) (api.MarkNotificationsReadResponseObject, error) {
	if err := f.Notif.MarkRead(ctx, deref(req.Body.Id)); err != nil {
		return nil, err
	}
	return api.MarkNotificationsRead204Response{}, nil
}

// GetNotificationSettings returns channels and quiet hours.
func (f *Features) GetNotificationSettings(ctx context.Context, _ api.GetNotificationSettingsRequestObject) (api.GetNotificationSettingsResponseObject, error) {
	return api.GetNotificationSettings200JSONResponse(toMap(f.Notif.Settings(ctx))), nil
}

// PutNotificationSettings stores channels and quiet hours.
func (f *Features) PutNotificationSettings(ctx context.Context, req api.PutNotificationSettingsRequestObject) (api.PutNotificationSettingsResponseObject, error) {
	s := monitor.DefaultNotifySettings()
	b, _ := json.Marshal(*req.Body)
	_ = json.Unmarshal(b, &s)
	if s.QuietStart < -1 || s.QuietStart > 23 || s.QuietEnd < -1 || s.QuietEnd > 23 {
		return nil, problem.ErrBadRequest
	}
	if err := f.Notif.SetSettings(ctx, s); err != nil {
		return nil, err
	}
	return api.PutNotificationSettings200JSONResponse(toMap(s)), nil
}

var _ = time.Second

// MonitorLogFollow is POST /v1/monitor/logs/follow (SSE): follows journalctl/docker logs of a monitored host until the client
// disconnects (MON-05). Events: chunk {text}, end {}.
func (f *Features) MonitorLogFollow() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var in struct {
			HostID string `json:"hostId"`
			Kind   string `json:"kind"`
			Name   string `json:"name"`
			Lines  int    `json:"lines"`
		}
		if json.NewDecoder(http.MaxBytesReader(w, r.Body, 4<<10)).Decode(&in) != nil {
			problem.Write(w, r, http.StatusBadRequest, problem.CodeBadRequest, "Bad Request")
			return
		}
		cmd, err := monitor.FollowCommand(in.Kind, in.Name, in.Lines)
		if err != nil {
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
		f.record(r.Context(), "monitor.logs.follow", "success", map[string]string{"kind": in.Kind})
		err = f.Mon.Follow(r.Context(), in.HostID, cmd, func(s string) { send("chunk", map[string]string{"text": s}) })
		if err != nil {
			send("error", map[string]string{"code": "follow_failed"})
		}
		send("end", map[string]any{})
	})
}
