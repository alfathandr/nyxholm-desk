package wax

import (
	"encoding/json"
	"fmt"
	"strings"
)

func sessionStatus(raw string) string {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "ready", "connected", "authenticated", "working", "open", "online":
		return "connected"
	case "qr", "qr_ready", "scan_qr", "scan_qr_code", "pairing", "awaiting_qr", "unpaired":
		return "qr"
	case "stopped", "stop", "idle", "created":
		return "stopped"
	case "starting", "connecting", "initializing", "authenticating", "loading", "reconnecting", "opening":
		return "connecting"
	default:
		return "disconnected"
	}
}

func parseSessions(body []byte) []Session {
	var rawList []map[string]any
	if err := json.Unmarshal(body, &rawList); err != nil {
		var wrapped map[string]json.RawMessage
		if json.Unmarshal(body, &wrapped) == nil {
			for _, key := range []string{"data", "items", "sessions", "results"} {
				if v, ok := wrapped[key]; ok && json.Unmarshal(v, &rawList) == nil {
					break
				}
			}
		}
	}
	strVal := func(m map[string]any, keys ...string) string {
		for _, k := range keys {
			if v, ok := m[k]; ok {
				switch t := v.(type) {
				case string:
					if s := strings.TrimSpace(t); s != "" {
						return s
					}
				case float64:
					return fmt.Sprintf("%.0f", t)
				}
			}
		}
		return ""
	}
	out := make([]Session, 0, len(rawList))
	for _, r := range rawList {
		id := strVal(r, "id", "sessionId", "name")
		if id == "" {
			continue
		}
		name := strVal(r, "name")
		if name == "" {
			name = id
		}
		phone := strVal(r, "phone", "number")
		if phone == "" {
			if me, ok := r["me"].(map[string]any); ok {
				phone = strVal(me, "user", "phone", "id")
			}
		}
		rawStatus := strVal(r, "status", "state")
		out = append(out, Session{
			ID:     id,
			Name:   name,
			Phone:  phone,
			Status: sessionStatus(rawStatus),
		})
	}
	return out
}
