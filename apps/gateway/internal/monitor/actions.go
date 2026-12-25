package monitor

import (
	"context"
	"errors"
	"fmt"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/sshx"
	"regexp"
	"strings"
	"time"
)

// Actions are limited to fixed verbs with validated names (MON-03, MON-05): no free-form commands.
var (
	serviceName   = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9@._:\\-]{0,127}\.service$`)
	containerName = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`)
	serviceVerbs  = map[string]bool{"start": true, "stop": true, "restart": true, "enable": true, "disable": true}
	containerVerb = map[string]bool{"restart": true, "stop": true, "start": true}
)

// ErrInvalidAction is returned for unknown verbs or malformed names.
var ErrInvalidAction = errors.New("monitor: invalid action")

// sudoWrap runs cmd directly as root or through non-interactive sudo otherwise.
func sudoWrap(cmd string) string {
	return fmt.Sprintf(`if [ "$(id -u)" = 0 ]; then %s; else sudo -n %s; fi`, cmd, cmd)
}

// ServiceCommand builds the command for a systemd action.
func ServiceCommand(name, verb string) (string, error) {
	if !serviceName.MatchString(name) || !serviceVerbs[verb] {
		return "", ErrInvalidAction
	}
	return sudoWrap(fmt.Sprintf("systemctl %s -- '%s'", verb, name)), nil
}

// ContainerCommand builds the command for a Docker action.
func ContainerCommand(name, verb string) (string, error) {
	if !containerName.MatchString(name) || !containerVerb[verb] {
		return "", ErrInvalidAction
	}
	return sudoWrap(fmt.Sprintf("docker %s -- '%s'", verb, name)), nil
}

// LogsCommand builds a bounded tail of journal or container logs (MON-05).
func LogsCommand(kind, name string, lines int) (string, error) {
	lines = min(max(lines, 10), 500)
	switch kind {
	case "service":
		if !serviceName.MatchString(name) {
			return "", ErrInvalidAction
		}
		return sudoWrap(fmt.Sprintf("journalctl -u '%s' -n %d --no-pager -o short-iso", name, lines)), nil
	case "container":
		if !containerName.MatchString(name) {
			return "", ErrInvalidAction
		}
		return sudoWrap(fmt.Sprintf("docker logs --tail %d --timestamps -- '%s' 2>&1", lines, name)), nil
	}
	return "", ErrInvalidAction
}

// ActionResult is the outcome of an action.
type ActionResult struct {
	OK     bool   `json:"ok"`
	Output string `json:"output"`
}

// Run executes a validated command on the host over its monitoring connection.
func (s *Service) Run(ctx context.Context, hostID, cmd string) (ActionResult, error) {
	s.mu.Lock()
	r := s.hosts[hostID]
	s.mu.Unlock()
	if r == nil {
		return ActionResult{}, ErrNotFound
	}
	cctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	out, err := s.exec(cctx, r, cmd+"; echo \"##exit=$?\"")
	if err != nil {
		return ActionResult{}, err
	}
	ok := strings.Contains(out, "##exit=0")
	if i := strings.LastIndex(out, "##exit="); i >= 0 {
		out = out[:i]
	}
	if len(out) > 64<<10 {
		out = out[len(out)-64<<10:]
	}
	return ActionResult{OK: ok, Output: strings.TrimSpace(out)}, nil
}

// FollowCommand builds a follow-mode log command (journalctl -f / docker logs -f) after the last `lines` lines (MON-05).
func FollowCommand(kind, name string, lines int) (string, error) {
	lines = min(max(lines, 10), 500)
	switch kind {
	case "service":
		if !serviceName.MatchString(name) {
			return "", ErrInvalidAction
		}
		return sudoWrap(fmt.Sprintf("journalctl -u '%s' -n %d -f --no-pager -o short-iso", name, lines)), nil
	case "container":
		if !containerName.MatchString(name) {
			return "", ErrInvalidAction
		}
		return sudoWrap(fmt.Sprintf("docker logs --tail %d -f --timestamps -- '%s' 2>&1", lines, name)), nil
	}
	return "", ErrInvalidAction
}

// chunkWriter forwards writes to a callback.
type chunkWriter struct{ fn func(string) }

func (c chunkWriter) Write(p []byte) (int, error) { c.fn(string(p)); return len(p), nil }

// Follow streams a long-running command from a dedicated SSH connection (the monitoring connection stays free) until ctx ends or
// maxFollow elapses.
func (s *Service) Follow(ctx context.Context, hostID, cmd string, onChunk func(string)) error {
	s.mu.Lock()
	r := s.hosts[hostID]
	var hops []sshx.Hop
	if r != nil {
		hops = toHops(r.cfg.Hops)
	}
	s.mu.Unlock()
	if r == nil {
		return ErrNotFound
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Minute)
	defer cancel()
	chain, err := sshx.Dial(ctx, hops, s.SSH.Policy, nil, 10*time.Second)
	if err != nil {
		return err
	}
	defer chain.Close()
	sess, err := chain.Target().NewSession()
	if err != nil {
		return err
	}
	defer func() { _ = sess.Close() }()
	w := chunkWriter{fn: onChunk}
	sess.Stdout, sess.Stderr = w, w
	done := make(chan error, 1)
	go func() { done <- sess.Run(cmd) }()
	select {
	case err = <-done:
		return err
	case <-ctx.Done():
		_ = sess.Close()
		return nil
	}
}

// Hops returns a copy of the resolved SSH hop chain for a registered monitored host.
func (s *Service) Hops(hostID string) ([]sshx.Hop, bool) {
	s.mu.Lock()
	r := s.hosts[hostID]
	var hops []sshx.Hop
	if r != nil {
		hops = toHops(r.cfg.Hops)
	}
	s.mu.Unlock()
	if r == nil || len(hops) == 0 {
		return nil, false
	}
	return hops, true
}
