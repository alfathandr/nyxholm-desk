// Package wafake is an in-memory OpenWA instance for tests and the e2e gateway: sessions, chats, messages, contacts, groups, labels
// and webhooks (with real HMAC signatures). It implements only the subset Nyxholm uses.
package wafake

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Key is the API key the fake accepts.
const Key = "e2e-openwa-key"

type obj = map[string]any

// Server is the fake.
type Server struct {
	*httptest.Server
	mu       sync.Mutex
	seq      int
	sessions []obj
	chats    map[string][]obj // session -> chats
	msgs     map[string][]obj // session|chat -> messages
	contacts []obj
	groups   map[string]obj
	labels   []obj
	hooks    map[string]obj // webhook id -> {session,url,secret}
	Calls    []string       // "METHOD path" log
	Tested   int
	Blocked  map[string]bool
	// PictureURL is the base of the profile-picture URLs returned by profile-pictures (set by tests).
	PictureURL string
}

// New returns a started fake with one connected session ("main") and a few chats.
func New() *Server {
	s := &Server{}
	s.reset()
	s.Server = httptest.NewServer(http.HandlerFunc(s.handle))
	return s
}

func (s *Server) reset() {
	s.seq = 0
	s.sessions = []obj{{"id": "main", "name": "Studio line", "status": "ready", "phone": "6281234567890", "engineLoaded": true}}
	s.chats = map[string][]obj{}
	s.msgs = map[string][]obj{}
	s.hooks = map[string]obj{}
	s.Blocked = map[string]bool{}
	s.Calls, s.Tested = nil, 0
	s.contacts = []obj{{"id": "6281111111111@c.us", "name": "Dewi Lestari", "number": "6281111111111"}, {"id": "6282222222222@c.us", "name": "Budi Santoso", "number": "6282222222222"}}
	s.labels = []obj{{"id": "l1", "name": "Customer", "color": "#14b8a6"}, {"id": "l2", "name": "Lead", "color": "#f97316"}}
	s.groups = map[string]obj{"120363000@g.us": {"id": "120363000@g.us", "name": "Project Atlas", "description": "Atlas team", "participants": []obj{{"id": "6281111111111@c.us", "isAdmin": true}, {"id": "6282222222222@c.us", "isAdmin": false}}, "announce": false, "inviteCode": "ABC123"}}
	now := time.Now().Unix()
	s.chats["main"] = []obj{
		{"id": "6281111111111@c.us", "name": "Dewi Lestari", "isGroup": false, "unreadCount": 2, "timestamp": now - 300, "labels": []string{"l1"}},
		{"id": "6282222222222@c.us", "name": "Budi Santoso", "isGroup": false, "unreadCount": 0, "timestamp": now - 7200},
		{"id": "120363000@g.us", "name": "Project Atlas", "isGroup": true, "unreadCount": 0, "timestamp": now - 86400},
	}
	s.addMsg("main", "6281111111111@c.us", obj{"body": "Halo, bisa kirim proposal hari ini?", "fromMe": false, "timestamp": now - 400})
	s.addMsg("main", "6281111111111@c.us", obj{"body": "Sekalian jadwal meeting ya", "fromMe": false, "timestamp": now - 300})
	s.addMsg("main", "6282222222222@c.us", obj{"body": "Terima kasih, invoice sudah dibayar.", "fromMe": false, "timestamp": now - 7200})
	s.addMsg("main", "120363000@g.us", obj{"body": "Deploy selesai", "fromMe": true, "timestamp": now - 86400, "ack": 3})
}

// Reset restores the seed data (e2e).
func (s *Server) Reset() { s.mu.Lock(); s.reset(); s.mu.Unlock() }

func (s *Server) nextID(p string) string { s.seq++; return fmt.Sprintf("%s%d", p, s.seq) }

func (s *Server) addMsg(session, chat string, m obj) obj {
	m["id"], m["chatId"] = s.nextID("m"), chat
	if _, ok := m["ack"]; !ok {
		m["ack"] = 1
	}
	if _, ok := m["type"]; !ok {
		m["type"] = "chat"
	}
	k := session + "|" + chat
	s.msgs[k] = append(s.msgs[k], m)
	for _, c := range s.chats[session] {
		if c["id"] == chat {
			c["timestamp"] = m["timestamp"]
		}
	}
	return m
}

func write(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

func readJSON(r *http.Request) obj {
	var in obj
	b, _ := io.ReadAll(io.LimitReader(r.Body, 40<<20))
	_ = json.Unmarshal(b, &in)
	if in == nil {
		in = obj{}
	}
	return in
}

func str(m obj, k string) string { v, _ := m[k].(string); return v }

func (s *Server) handle(w http.ResponseWriter, r *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.Calls = append(s.Calls, r.Method+" "+r.URL.Path)
	if r.URL.Path == "/api/health" {
		write(w, 200, obj{"status": "ok", "version": "0.10.6"})
		return
	}
	if r.Header.Get("X-API-Key") != Key {
		write(w, 401, obj{"message": "invalid api key"})
		return
	}
	p := strings.TrimPrefix(r.URL.Path, "/api")
	q := r.URL.Query()
	switch {
	case p == "/auth/validate":
		write(w, 200, obj{"valid": true, "role": "operator"})
	case p == "/webhooks/delivery-failures":
		write(w, 200, []obj{})
	case p == "/search":
		out := []obj{}
		needle := strings.ToLower(q.Get("q"))
		for k, list := range s.msgs {
			for _, m := range list {
				if needle != "" && strings.Contains(strings.ToLower(str(m, "body")), needle) {
					c := obj{}
					for a, b := range m {
						c[a] = b
					}
					c["session"] = strings.SplitN(k, "|", 2)[0]
					out = append(out, c)
				}
			}
		}
		write(w, 200, out)
	case p == "/sessions" && r.Method == "GET":
		write(w, 200, s.sessions)
	case p == "/sessions" && r.Method == "POST":
		in := readJSON(r)
		id := strings.ToLower(strings.ReplaceAll(str(in, "name"), " ", "-"))
		if id == "" {
			id = s.nextID("s")
		}
		ses := obj{"id": id, "name": str(in, "name"), "status": "qr_ready", "engineLoaded": true}
		s.sessions = append(s.sessions, ses)
		s.chats[id] = []obj{}
		write(w, 201, ses)
	case strings.HasPrefix(p, "/sessions/"):
		s.session(w, r, strings.TrimPrefix(p, "/sessions/"), q)
	default:
		write(w, 404, obj{"message": "not found"})
	}
}

func (s *Server) find(id string) obj {
	for _, x := range s.sessions {
		if x["id"] == id {
			return x
		}
	}
	return nil
}

func (s *Server) session(w http.ResponseWriter, r *http.Request, rest string, q map[string][]string) {
	id, sub, _ := strings.Cut(rest, "/")
	ses := s.find(id)
	if ses == nil {
		write(w, 404, obj{"message": "session not found"})
		return
	}
	get := func(k string) string {
		if v := q[k]; len(v) > 0 {
			return v[0]
		}
		return ""
	}
	switch {
	case sub == "" && r.Method == "GET":
		write(w, 200, ses)
	case sub == "" && r.Method == "DELETE":
		for i, x := range s.sessions {
			if x["id"] == id {
				s.sessions = append(s.sessions[:i], s.sessions[i+1:]...)
				break
			}
		}
		w.WriteHeader(204)
	case sub == "start" || sub == "restart":
		if ses["engineLoaded"] != true {
			ses["status"] = "qr_ready"
		}
		ses["engineLoaded"] = true
		write(w, 200, ses)
	case sub == "stop" || sub == "force-kill" || sub == "logout":
		ses["status"] = "stopped"
		ses["engineLoaded"] = false
		if sub == "logout" {
			ses["status"] = "disconnected"
		}
		write(w, 200, ses)
	case sub == "qr":
		if ses["status"] != "qr_ready" {
			write(w, 400, obj{"message": "QR not ready"})
			return
		}
		write(w, 200, obj{"qrCode": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgYGD4DwABBAEAHnOcQAAAAABJRU5ErkJggg==", "status": ses["status"]})
	case sub == "pairing-code":
		phone := str(readJSON(r), "phoneNumber")
		if len(phone) < 6 || len(phone) > 15 || strings.HasPrefix(phone, "620") || strings.Trim(phone, "0123456789") != "" {
			write(w, 400, obj{"message": "invalid phoneNumber"})
			return
		}
		if ses["status"] != "qr_ready" {
			write(w, 409, obj{"message": "session not ready for pairing"})
			return
		}
		write(w, 201, obj{"pairingCode": "ABCD1234", "status": "qr_ready"})
	case sub == "profile" && r.Method == "GET":
		write(w, 200, obj{"name": ses["name"], "about": ses["about"], "phone": ses["phone"]})
	case sub == "profile":
		for k, v := range readJSON(r) {
			ses[k] = v
		}
		write(w, 200, ses)
	case sub == "webhooks" && r.Method == "POST":
		in := readJSON(r)
		hid := s.nextID("wh")
		s.hooks[hid] = obj{"session": id, "url": str(in, "url"), "secret": str(in, "secret")}
		write(w, 201, obj{"id": hid})
	case strings.HasPrefix(sub, "webhooks/") && strings.HasSuffix(sub, "/test"):
		hid := strings.TrimSuffix(strings.TrimPrefix(sub, "webhooks/"), "/test")
		if h, ok := s.hooks[hid]; ok {
			s.Tested++
			go s.deliver(h, obj{"id": "test-" + hid, "event": "webhook.test", "session": id, "data": obj{}})
		}
		write(w, 200, obj{"ok": true})
	case strings.HasPrefix(sub, "webhooks/") && r.Method == "DELETE":
		delete(s.hooks, strings.TrimPrefix(sub, "webhooks/"))
		w.WriteHeader(204)
	case sub == "chats" && r.Method == "GET":
		list := append([]obj(nil), s.chats[id]...)
		sort.Slice(list, func(i, j int) bool { return num(list[i]["timestamp"]) > num(list[j]["timestamp"]) })
		out := []obj{}
		for _, c := range list {
			cc := obj{}
			for a, b := range c {
				cc[a] = b
			}
			if ms := s.msgs[id+"|"+str(c, "id")]; len(ms) > 0 {
				last := ms[len(ms)-1]
				cc["lastMessage"] = obj{"body": last["body"], "fromMe": last["fromMe"], "timestamp": last["timestamp"]}
			}
			out = append(out, cc)
		}
		write(w, 200, out)
	case strings.HasPrefix(sub, "chats/"):
		parts := strings.Split(strings.TrimPrefix(sub, "chats/"), "/")
		chat := parts[0]
		act := ""
		if len(parts) > 1 {
			act = parts[1]
		}
		for _, c := range s.chats[id] {
			if c["id"] == chat {
				switch act {
				case "read":
					c["unreadCount"] = 0
				case "unread":
					c["unreadCount"] = 1
				case "labels":
					in := readJSON(r)
					ls, _ := c["labels"].([]string)
					if r.Method == "DELETE" {
						n := []string{}
						for _, l := range ls {
							if l != str(in, "labelId") && l != get("labelId") {
								n = append(n, l)
							}
						}
						c["labels"] = n
					} else {
						c["labels"] = append(ls, str(in, "labelId"))
					}
				}
			}
		}
		if act == "" && r.Method == "DELETE" {
			list := s.chats[id]
			for i, c := range list {
				if c["id"] == chat {
					s.chats[id] = append(list[:i], list[i+1:]...)
					break
				}
			}
		}
		write(w, 200, obj{"ok": true})
	case sub == "messages" && r.Method == "GET":
		chat := get("chatId")
		list := s.msgs[id+"|"+chat]
		if b, err := strconv.ParseInt(get("before"), 10, 64); err == nil && b > 0 {
			older := []obj{}
			for _, m := range list {
				if int64(num(m["timestamp"])) < b {
					older = append(older, m)
				}
			}
			list = older
		}
		lim := 50
		if len(list) > lim {
			list = list[len(list)-lim:]
		}
		write(w, 200, list)
	case sub == "messages" && r.Method == "POST":
		in := readJSON(r)
		m := obj{"body": str(in, "text"), "fromMe": true, "timestamp": time.Now().Unix(), "type": firstStr(str(in, "type"), "chat")}
		if str(in, "quotedMessageId") != "" {
			m["quotedMessageId"] = str(in, "quotedMessageId")
		}
		for _, k := range []string{"latitude", "longitude", "name", "question", "options", "contactId", "ptt"} {
			if v, ok := in[k]; ok {
				m[k] = v
			}
		}
		if b64 := str(in, "mediaBase64"); b64 != "" {
			m["media"] = obj{"id": "media" + s.nextID(""), "mimetype": str(in, "mimetype"), "filename": str(in, "filename")}
			m["body"] = str(in, "caption")
		}
		write(w, 201, s.addMsg(id, str(in, "chatId"), m))
	case strings.HasPrefix(sub, "messages/") && strings.HasSuffix(sub, "/history"):
		write(w, 200, s.msgs[id+"|"+strings.TrimSuffix(strings.TrimPrefix(sub, "messages/"), "/history")])
	case strings.HasPrefix(sub, "calls/") && strings.HasSuffix(sub, "/reject"):
		s.Calls = append(s.Calls, "REJECT "+strings.TrimSuffix(strings.TrimPrefix(sub, "calls/"), "/reject"))
		write(w, 200, obj{"ok": true})
	case sub == "groups/join" && r.Method == "POST":
		gid := s.nextID("1203") + "@g.us"
		s.groups[gid] = obj{"id": gid, "name": "Joined " + str(readJSON(r), "code"), "description": "", "participants": []obj{}, "announce": false, "inviteCode": "J"}
		write(w, 200, s.groups[gid])
	case strings.HasPrefix(sub, "messages/"):
		parts := strings.Split(strings.TrimPrefix(sub, "messages/"), "/")
		mid := parts[0]
		var target obj
		for _, list := range s.msgs {
			for _, m := range list {
				if m["id"] == mid {
					target = m
				}
			}
		}
		if target == nil {
			write(w, 404, obj{"message": "message not found"})
			return
		}
		switch {
		case len(parts) > 1 && parts[1] == "react":
			target["reaction"] = str(readJSON(r), "emoji")
		case len(parts) > 1 && parts[1] == "forward":
			cp := obj{"body": target["body"], "fromMe": true, "timestamp": time.Now().Unix(), "forwarded": true}
			s.addMsg(id, str(readJSON(r), "chatId"), cp)
		case r.Method == "PATCH":
			target["body"], target["edited"] = str(readJSON(r), "text"), true
		case r.Method == "DELETE":
			target["revoked"], target["body"] = true, ""
		}
		write(w, 200, target)
	case sub == "contacts" && r.Method == "GET":
		write(w, 200, s.contacts)
	case strings.HasPrefix(sub, "contacts/check/"):
		n := strings.TrimPrefix(sub, "contacts/check/")
		write(w, 200, obj{"exists": strings.HasPrefix(n, "62"), "id": n + "@c.us"})
	case strings.HasPrefix(sub, "contacts/") && (strings.HasSuffix(sub, "/block") || strings.HasSuffix(sub, "/unblock")):
		parts := strings.Split(sub, "/")
		s.Blocked[parts[1]] = parts[2] == "block"
		write(w, 200, obj{"ok": true})
	case sub == "contacts/profile-pictures":
		out := obj{}
		for _, id := range strings.Split(get("ids"), ",") {
			if id != "" {
				out[id] = s.PictureURL + "/" + strings.Split(id, "@")[0] + ".png"
			}
		}
		write(w, 200, out)
	case sub == "labels":
		write(w, 200, s.labels)
	case sub == "groups" && r.Method == "GET":
		out := []obj{}
		for _, g := range s.groups {
			out = append(out, g)
		}
		write(w, 200, out)
	case sub == "groups" && r.Method == "POST":
		in := readJSON(r)
		gid := s.nextID("1203") + "@g.us"
		g := obj{"id": gid, "name": str(in, "name"), "description": "", "participants": []obj{}, "announce": false, "inviteCode": "NEW" + gid[:3]}
		s.groups[gid] = g
		s.chats[id] = append(s.chats[id], obj{"id": gid, "name": g["name"], "isGroup": true, "unreadCount": 0, "timestamp": time.Now().Unix()})
		write(w, 201, g)
	case strings.HasPrefix(sub, "groups/"):
		parts := strings.Split(strings.TrimPrefix(sub, "groups/"), "/")
		g := s.groups[parts[0]]
		if g == nil {
			write(w, 404, obj{"message": "group not found"})
			return
		}
		act := ""
		if len(parts) > 1 {
			act = parts[1]
		}
		in := readJSON(r)
		ps, _ := g["participants"].([]obj)
		ids := func() []string {
			var out []string
			if l, ok := in["participants"].([]any); ok {
				for _, x := range l {
					out = append(out, fmt.Sprint(x))
				}
			}
			return out
		}
		switch {
		case act == "" && r.Method == "PATCH":
			for _, k := range []string{"name", "description", "announce", "locked", "ephemeral"} {
				if v, ok := in[k]; ok {
					g[k] = v
				}
			}
		case act == "participants" && r.Method == "POST":
			for _, p := range ids() {
				ps = append(ps, obj{"id": p, "isAdmin": false})
			}
			g["participants"] = ps
		case act == "participants" && r.Method == "DELETE":
			rm := map[string]bool{}
			for _, p := range ids() {
				rm[p] = true
			}
			n := []obj{}
			for _, p := range ps {
				if !rm[str(p, "id")] {
					n = append(n, p)
				}
			}
			g["participants"] = n
		case act == "admins":
			set := r.Method == "POST"
			for _, p := range ps {
				for _, t := range ids() {
					if p["id"] == t {
						p["isAdmin"] = set
					}
				}
			}
		case act == "invite-code" && r.Method == "DELETE":
			g["inviteCode"] = "REV" + s.nextID("")
		case act == "leave":
			delete(s.groups, parts[0])
		}
		write(w, 200, g)
	default:
		write(w, 404, obj{"message": "not found"})
	}
}

func firstStr(v ...string) string {
	for _, x := range v {
		if x != "" {
			return x
		}
	}
	return ""
}

func num(v any) float64 {
	f, _ := v.(float64)
	if f == 0 {
		if i, ok := v.(int64); ok {
			return float64(i)
		}
	}
	return f
}

func (s *Server) deliver(h obj, ev obj) {
	body, _ := json.Marshal(ev)
	m := hmac.New(sha256.New, []byte(str(h, "secret")))
	m.Write(body)
	req, err := http.NewRequest(http.MethodPost, str(h, "url"), bytes.NewReader(body))
	if err != nil {
		return
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-OpenWA-Signature", "sha256="+hex.EncodeToString(m.Sum(nil)))
	resp, err := http.DefaultClient.Do(req)
	if err == nil {
		_ = resp.Body.Close()
	}
}

// Incoming adds a message to a chat and delivers `message.received` to every registered webhook of the session.
func (s *Server) Incoming(session, chat, name, body string) {
	s.mu.Lock()
	if !s.has(session, chat) {
		s.chats[session] = append(s.chats[session], obj{"id": chat, "name": name, "isGroup": strings.HasSuffix(chat, "@g.us"), "unreadCount": 0, "timestamp": time.Now().Unix()})
	}
	m := s.addMsg(session, chat, obj{"body": body, "fromMe": false, "timestamp": time.Now().Unix()})
	for _, c := range s.chats[session] {
		if c["id"] == chat {
			c["unreadCount"] = int(num2(c["unreadCount"])) + 1
		}
	}
	ev := obj{"id": fmt.Sprint(m["id"]), "event": "message.received", "session": session, "data": obj{"id": m["id"], "chatId": chat, "from": chat, "pushName": name, "body": body, "timestamp": m["timestamp"], "fromMe": false}}
	hooks := s.hookList(session)
	s.mu.Unlock()
	for _, h := range hooks {
		s.deliver(h, ev)
	}
}

// Event delivers an arbitrary event (session.qr, session.disconnected, call.received…).
func (s *Server) Event(session, event string, data obj) {
	s.mu.Lock()
	if ses := s.find(session); ses != nil {
		switch event {
		case "session.disconnected":
			ses["status"] = "disconnected"
			ses["engineLoaded"] = false
		case "session.qr":
			ses["status"] = "qr_ready"
			ses["engineLoaded"] = true
		case "session.ready":
			ses["status"] = "ready"
			ses["engineLoaded"] = true
		}
	}
	s.seq++
	ev := obj{"id": fmt.Sprintf("ev%d", s.seq), "event": event, "session": session, "data": data}
	hooks := s.hookList(session)
	s.mu.Unlock()
	for _, h := range hooks {
		s.deliver(h, ev)
	}
}

func (s *Server) has(session, chat string) bool {
	for _, c := range s.chats[session] {
		if c["id"] == chat {
			return true
		}
	}
	return false
}

func num2(v any) float64 {
	switch x := v.(type) {
	case int:
		return float64(x)
	case float64:
		return x
	}
	return 0
}

func (s *Server) hookList(session string) []obj {
	var out []obj
	for _, h := range s.hooks {
		if h["session"] == session {
			out = append(out, h)
		}
	}
	return out
}

// Webhooks returns the number of registered webhooks and how often a test was requested.
func (s *Server) Webhooks() (int, int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.hooks), s.Tested
}

// Sent returns the bodies of messages sent by us in a chat.
func (s *Server) Sent(session, chat string) []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	var out []string
	for _, m := range s.msgs[session+"|"+chat] {
		if m["fromMe"] == true {
			out = append(out, str(m, "body"))
		}
	}
	return out
}
