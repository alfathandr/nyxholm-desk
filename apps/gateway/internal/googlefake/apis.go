package googlefake

import (
	"bytes"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"mime"
	"mime/multipart"
	"net/http"
	"net/mail"
	"sort"
	"strconv"
	"strings"
	"time"
)

// Everything below runs while the Server mutex is held (serve locks it).

func newID() string {
	b := make([]byte, 8)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

func jsonOut(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

func gerr(w http.ResponseWriter, code int, msg string) {
	jsonOut(w, code, map[string]any{"error": map[string]any{"code": code, "message": msg}})
}

func readJSON(r *http.Request) map[string]any {
	b, _ := io.ReadAll(io.LimitReader(r.Body, 50<<20))
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	if m == nil {
		m = map[string]any{}
	}
	return m
}

func str(m map[string]any, k string) string { s, _ := m[k].(string); return s }

// apiState is the data behind the Calendar, Tasks, Gmail, People and Drive-files fakes.
type apiState struct {
	watch  map[string]string // Calendar push channel (id, address, token)
	cal    calState
	tasks  taskState
	boxes  map[string]*mailbox
	drive  map[string]*dfile
	ver    int
	People []map[string]string
}

func (s *Server) st() *apiState {
	if s.apis == nil {
		s.apis = &apiState{boxes: map[string]*mailbox{}, drive: map[string]*dfile{}, cal: calState{events: map[string]map[string]*calEvent{}}, tasks: taskState{tasks: map[string][]map[string]any{}},
			People: []map[string]string{{"name": "Dewi Lestari", "email": "dewi@client.example"}, {"name": "Budi Santoso", "email": "budi@client.example"}, {"name": "Siti Rahma", "email": "siti@studio.example"}}}
	}
	return s.apis
}

// emailOf maps the bearer token to the Google account it belongs to.
func (s *Server) emailOf(r *http.Request) (string, bool) {
	tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
	switch {
	case tok == s.AccessToken:
		return s.IDEmail, true
	case strings.HasPrefix(tok, "ya29."):
		return strings.TrimPrefix(tok, "ya29."), true
	}
	return "", false
}

// serveAPI handles the non-appData Google APIs. It reports whether the path was one of them.
func (s *Server) serveAPI(w http.ResponseWriter, r *http.Request) bool {
	p := r.URL.Path
	var h func(w http.ResponseWriter, r *http.Request, email, path string)
	var rest string
	switch {
	case strings.HasPrefix(p, "/calendar/v3/"):
		h, rest = s.calendar, strings.TrimPrefix(p, "/calendar/v3")
	case strings.HasPrefix(p, "/tasks/v1/"):
		h, rest = s.tasksAPI, strings.TrimPrefix(p, "/tasks/v1")
	case strings.HasPrefix(p, "/gmail/v1/"):
		h, rest = s.gmail, strings.TrimPrefix(p, "/gmail/v1")
	case strings.HasPrefix(p, "/people/v1/"):
		h, rest = s.peopleAPI, strings.TrimPrefix(p, "/people/v1")
	case strings.HasPrefix(p, "/gdrive/"):
		h, rest = s.driveFiles, strings.TrimPrefix(p, "/gdrive")
	default:
		return false
	}
	email, ok := s.emailOf(r)
	if !ok {
		gerr(w, 401, "Invalid Credentials")
		return true
	}
	s.APICalls = append(s.APICalls, r.Method+" "+p)
	h(w, r, email, rest)
	return true
}

// ----------------------------------------------------------------------------------------------- Calendar

type calEvent struct {
	m   map[string]any
	ver int
	// exceptions overrides single instances of a recurring event, keyed by the instance's original start (RFC3339 or date).
	exceptions map[string]map[string]any
}

type calState struct {
	events map[string]map[string]*calEvent // calendar -> id -> event
}

func (s *Server) calendar(w http.ResponseWriter, r *http.Request, email, path string) {
	st := s.st()
	switch {
	case path == "/users/me/calendarList":
		jsonOut(w, 200, map[string]any{"items": []map[string]any{
			{"id": "primary", "summary": email, "primary": true, "backgroundColor": "#9fe1e7", "timeZone": "Asia/Jakarta", "accessRole": "owner", "selected": true},
			{"id": "id.indonesian#holiday@group.v.calendar.google.com", "summary": "Holidays in Indonesia", "backgroundColor": "#f4511e", "accessRole": "reader", "selected": true},
		}})
	case strings.HasPrefix(path, "/users/me/calendarList/"):
		jsonOut(w, 200, map[string]any{"id": strings.TrimPrefix(path, "/users/me/calendarList/")})
	case path == "/freeBusy":
		in := readJSON(r)
		cals := map[string]any{}
		if items, ok := in["items"].([]any); ok {
			for _, it := range items {
				id := str(it.(map[string]any), "id")
				cals[id] = map[string]any{"busy": []any{}}
			}
		}
		jsonOut(w, 200, map[string]any{"calendars": cals})
	case strings.HasSuffix(path, "/events/watch") && r.Method == "POST":
		in := readJSON(r)
		st.watch = map[string]string{"id": str(in, "id"), "address": str(in, "address"), "token": str(in, "token")}
		jsonOut(w, 200, map[string]any{"kind": "api#channel", "id": str(in, "id"), "resourceId": "res-" + str(in, "id")[:8], "expiration": strconv.FormatInt(time.Now().Add(7*24*time.Hour).UnixMilli(), 10)})
	case path == "/channels/stop" && r.Method == "POST":
		st.watch = nil
		w.WriteHeader(204)
	case path == "/colors":
		jsonOut(w, 200, map[string]any{"event": map[string]any{"1": map[string]string{"background": "#a4bdfc", "foreground": "#1d1d1d"}}})
	default:
		s.calEvents(w, r, path)
	}
	_ = st
}

func (s *Server) calEvents(w http.ResponseWriter, r *http.Request, path string) {
	st := s.st()
	parts := strings.Split(strings.TrimPrefix(path, "/calendars/"), "/")
	if len(parts) < 2 || parts[1] != "events" {
		gerr(w, 404, "not found")
		return
	}
	cal := parts[0]
	if st.cal.events[cal] == nil {
		st.cal.events[cal] = map[string]*calEvent{}
	}
	evs := st.cal.events[cal]
	q := r.URL.Query()
	switch {
	case len(parts) == 2 && r.Method == "GET":
		since := 0
		if tok := q.Get("syncToken"); tok != "" {
			n, err := strconv.Atoi(strings.TrimPrefix(tok, "sync-"))
			if err != nil {
				gerr(w, 410, "Sync token is no longer valid")
				return
			}
			since = n
		}
		timeMin, timeMax := parseTime(q.Get("timeMin")), parseTime(q.Get("timeMax"))
		single := q.Get("singleEvents") == "true"
		items := []map[string]any{}
		ids := make([]string, 0, len(evs))
		for id := range evs {
			ids = append(ids, id)
		}
		sort.Strings(ids)
		for _, id := range ids {
			e := evs[id]
			if since > 0 && e.ver <= since {
				continue
			}
			if str(e.m, "status") == "cancelled" && since == 0 && q.Get("showDeleted") != "true" {
				continue
			}
			if search := strings.ToLower(q.Get("q")); search != "" && !strings.Contains(strings.ToLower(str(e.m, "summary")+" "+str(e.m, "description")), search) {
				continue
			}
			if single && since == 0 {
				items = append(items, expand(e, timeMin, timeMax)...)
				continue
			}
			if since == 0 && !overlaps(e.m, timeMin, timeMax) && e.m["recurrence"] == nil {
				continue
			}
			items = append(items, e.m)
		}
		sort.SliceStable(items, func(i, j int) bool { return startOf(items[i]).Before(startOf(items[j])) })
		jsonOut(w, 200, map[string]any{"kind": "calendar#events", "items": items, "nextSyncToken": fmt.Sprintf("sync-%d", st.ver), "timeZone": "Asia/Jakarta"})
	case len(parts) == 2 && r.Method == "POST":
		in := readJSON(r)
		st.ver++
		id := str(in, "id")
		if id == "" {
			id = newID()
		}
		in["id"], in["status"], in["kind"] = id, "confirmed", "calendar#event"
		in["created"], in["updated"] = time.Now().UTC().Format(time.RFC3339), time.Now().UTC().Format(time.RFC3339)
		in["htmlLink"] = "https://calendar.example/event/" + id
		if cd, ok := in["conferenceData"].(map[string]any); ok && cd["createRequest"] != nil && q.Get("conferenceDataVersion") == "1" {
			in["hangoutLink"] = "https://meet.example/" + id
			in["conferenceData"] = map[string]any{"entryPoints": []map[string]string{{"entryPointType": "video", "uri": "https://meet.example/" + id}}}
		}
		evs[id] = &calEvent{m: in, ver: st.ver}
		jsonOut(w, 200, in)
	default:
		if len(parts) < 3 {
			gerr(w, 404, "not found")
			return
		}
		id := parts[2]
		base, instKey := splitInstance(id)
		e := evs[base]
		if e == nil {
			gerr(w, 404, "Not Found")
			return
		}
		if len(parts) == 4 && parts[3] == "instances" {
			items := expand(e, parseTime(q.Get("timeMin")), parseTime(q.Get("timeMax")))
			jsonOut(w, 200, map[string]any{"items": items})
			return
		}
		if len(parts) == 4 && parts[3] == "move" {
			jsonOut(w, 200, e.m)
			return
		}
		switch r.Method {
		case "GET":
			jsonOut(w, 200, e.m)
		case "PATCH", "PUT":
			in := readJSON(r)
			st.ver++
			if instKey != "" { // edit only this instance of a recurring event
				if e.exceptions == nil {
					e.exceptions = map[string]map[string]any{}
				}
				ex := e.exceptions[instKey]
				if ex == nil {
					ex = map[string]any{}
				}
				for k, v := range in {
					ex[k] = v
				}
				e.exceptions[instKey] = ex
				e.ver = st.ver
				jsonOut(w, 200, ex)
				return
			}
			if r.Method == "PUT" {
				in["id"] = base
				e.m = in
			} else {
				for k, v := range in {
					e.m[k] = v
				}
			}
			e.m["updated"] = time.Now().UTC().Format(time.RFC3339)
			e.ver = st.ver
			jsonOut(w, 200, e.m)
		case "DELETE":
			st.ver++
			if instKey != "" {
				if e.exceptions == nil {
					e.exceptions = map[string]map[string]any{}
				}
				e.exceptions[instKey] = map[string]any{"status": "cancelled"}
			} else {
				e.m["status"] = "cancelled"
			}
			e.ver = st.ver
			w.WriteHeader(204)
		default:
			gerr(w, 405, "method")
		}
	}
}

func splitInstance(id string) (base, key string) {
	if i := strings.LastIndex(id, "_2"); i > 0 && strings.Contains(id[i:], "T") || (i > 0 && len(id[i+1:]) == 8) {
		return id[:i], id[i+1:]
	}
	return id, ""
}

func parseTime(s string) time.Time {
	t, _ := time.Parse(time.RFC3339, s)
	return t
}

func startOf(m map[string]any) time.Time {
	st, _ := m["start"].(map[string]any)
	if dt := str(st, "dateTime"); dt != "" {
		t, _ := time.Parse(time.RFC3339, dt)
		return t
	}
	t, _ := time.Parse("2006-01-02", str(st, "date"))
	return t
}

func endOf(m map[string]any) time.Time {
	en, _ := m["end"].(map[string]any)
	if dt := str(en, "dateTime"); dt != "" {
		t, _ := time.Parse(time.RFC3339, dt)
		return t
	}
	t, _ := time.Parse("2006-01-02", str(en, "date"))
	return t
}

func overlaps(m map[string]any, min, max time.Time) bool {
	if !max.IsZero() && !startOf(m).Before(max) {
		return false
	}
	if !min.IsZero() && !endOf(m).After(min) {
		return false
	}
	return true
}

// expand returns the instances of e within [min,max) (a single entry for a non-recurring event). Supports FREQ=DAILY|WEEKLY|MONTHLY
// with INTERVAL, COUNT, UNTIL and BYDAY (weekly), which is what the UI produces.
func expand(e *calEvent, min, max time.Time) []map[string]any {
	if str(e.m, "status") == "cancelled" {
		return nil
	}
	rec, _ := e.m["recurrence"].([]any)
	if len(rec) == 0 {
		if overlaps(e.m, min, max) {
			return []map[string]any{e.m}
		}
		return nil
	}
	rule := map[string]string{}
	for _, x := range rec {
		line, _ := x.(string)
		if strings.HasPrefix(line, "RRULE:") {
			for _, kv := range strings.Split(strings.TrimPrefix(line, "RRULE:"), ";") {
				if k, v, ok := strings.Cut(kv, "="); ok {
					rule[k] = v
				}
			}
		}
	}
	interval, _ := strconv.Atoi(rule["INTERVAL"])
	if interval < 1 {
		interval = 1
	}
	count, _ := strconv.Atoi(rule["COUNT"])
	until, _ := time.Parse("20060102T150405Z", rule["UNTIL"])
	if until.IsZero() {
		until, _ = time.Parse("20060102", rule["UNTIL"])
	}
	start := startOf(e.m)
	dur := endOf(e.m).Sub(start)
	allDay := str(e.m["start"].(map[string]any), "date") != ""
	days := map[time.Weekday]bool{}
	for _, d := range strings.Split(rule["BYDAY"], ",") {
		for i, n := range []string{"SU", "MO", "TU", "WE", "TH", "FR", "SA"} {
			if d == n {
				days[time.Weekday(i)] = true
			}
		}
	}
	var out []map[string]any
	n := 0
	for i := 0; i < 2000; i++ {
		var t time.Time
		switch rule["FREQ"] {
		case "DAILY":
			t = start.AddDate(0, 0, i*interval)
		case "WEEKLY":
			if len(days) == 0 {
				t = start.AddDate(0, 0, 7*i*interval)
			} else {
				// walk day by day inside each interval-week
				weeks, off := i/7, i%7
				t = start.AddDate(0, 0, 7*weeks*interval+off)
				if !days[t.Weekday()] {
					continue
				}
			}
		case "MONTHLY":
			t = start.AddDate(0, i*interval, 0)
		default:
			t = start.AddDate(1*i*interval, 0, 0)
		}
		if t.Before(start) {
			continue
		}
		n++
		if count > 0 && n > count {
			break
		}
		if !until.IsZero() && t.After(until.Add(24*time.Hour-time.Second)) {
			break
		}
		if !max.IsZero() && !t.Before(max) {
			break
		}
		if !min.IsZero() && !t.Add(dur).After(min) {
			continue
		}
		key := t.UTC().Format("20060102T150405Z")
		if allDay {
			key = t.Format("20060102")
		}
		inst := map[string]any{}
		for k, v := range e.m {
			if k != "recurrence" {
				inst[k] = v
			}
		}
		inst["id"], inst["recurringEventId"] = str(e.m, "id")+"_"+key, str(e.m, "id")
		if allDay {
			inst["start"], inst["end"] = map[string]any{"date": t.Format("2006-01-02")}, map[string]any{"date": t.Add(dur).Format("2006-01-02")}
		} else {
			tz := str(e.m["start"].(map[string]any), "timeZone")
			inst["start"] = map[string]any{"dateTime": t.Format(time.RFC3339), "timeZone": tz}
			inst["end"] = map[string]any{"dateTime": t.Add(dur).Format(time.RFC3339), "timeZone": tz}
		}
		inst["originalStartTime"] = inst["start"]
		if ex, ok := e.exceptions[key]; ok {
			if str(ex, "status") == "cancelled" {
				continue
			}
			for k, v := range ex {
				inst[k] = v
			}
		}
		out = append(out, inst)
	}
	return out
}

// ----------------------------------------------------------------------------------------------- Tasks

type taskState struct {
	lists []map[string]any
	tasks map[string][]map[string]any
}

func (s *Server) tasksAPI(w http.ResponseWriter, r *http.Request, _ string, path string) {
	st := s.st()
	if st.tasks.lists == nil {
		st.tasks.lists = []map[string]any{{"id": "@default", "title": "My Tasks", "kind": "tasks#taskList"}}
	}
	if path == "/users/@me/lists" {
		if r.Method == "POST" {
			in := readJSON(r)
			in["id"], in["kind"] = newID(), "tasks#taskList"
			st.tasks.lists = append(st.tasks.lists, in)
			jsonOut(w, 200, in)
			return
		}
		jsonOut(w, 200, map[string]any{"items": st.tasks.lists})
		return
	}
	if strings.HasPrefix(path, "/users/@me/lists/") {
		id := strings.TrimPrefix(path, "/users/@me/lists/")
		for i, l := range st.tasks.lists {
			if l["id"] != id {
				continue
			}
			switch r.Method {
			case "PATCH":
				for k, v := range readJSON(r) {
					l[k] = v
				}
				jsonOut(w, 200, l)
			case "DELETE":
				st.tasks.lists = append(st.tasks.lists[:i], st.tasks.lists[i+1:]...)
				w.WriteHeader(204)
			default:
				jsonOut(w, 200, l)
			}
			return
		}
		gerr(w, 404, "Not Found")
		return
	}
	parts := strings.Split(strings.TrimPrefix(path, "/lists/"), "/")
	list := parts[0]
	tasks := st.tasks.tasks[list]
	q := r.URL.Query()
	switch {
	case len(parts) == 2 && parts[1] == "clear":
		kept := tasks[:0]
		for _, t := range tasks {
			if t["status"] != "completed" {
				kept = append(kept, t)
			}
		}
		st.tasks.tasks[list] = kept
		w.WriteHeader(204)
	case len(parts) == 2 && parts[1] == "tasks" && r.Method == "GET":
		out := []map[string]any{}
		for _, t := range tasks {
			if t["status"] == "completed" && q.Get("showCompleted") == "false" {
				continue
			}
			out = append(out, t)
		}
		jsonOut(w, 200, map[string]any{"items": out})
	case len(parts) == 2 && parts[1] == "tasks" && r.Method == "POST":
		in := readJSON(r)
		in["id"], in["kind"], in["status"], in["updated"] = newID(), "tasks#task", orStr(str(in, "status"), "needsAction"), time.Now().UTC().Format(time.RFC3339)
		if p := q.Get("parent"); p != "" {
			in["parent"] = p
		}
		st.tasks.tasks[list] = insertAfter(tasks, in, q.Get("previous"))
		jsonOut(w, 200, in)
	case len(parts) >= 3:
		id := parts[2]
		for i, t := range tasks {
			if t["id"] != id {
				continue
			}
			switch {
			case len(parts) == 4 && parts[3] == "move":
				cur := append(tasks[:i:i], tasks[i+1:]...)
				delete(t, "parent")
				if p := q.Get("parent"); p != "" {
					t["parent"] = p
				}
				st.tasks.tasks[list] = insertAfter(cur, t, q.Get("previous"))
				jsonOut(w, 200, t)
			case r.Method == "PATCH":
				for k, v := range readJSON(r) {
					t[k] = v
				}
				if t["status"] == "needsAction" {
					delete(t, "completed")
				}
				jsonOut(w, 200, t)
			case r.Method == "DELETE":
				st.tasks.tasks[list] = append(tasks[:i], tasks[i+1:]...)
				w.WriteHeader(204)
			default:
				jsonOut(w, 200, t)
			}
			return
		}
		gerr(w, 404, "Not Found")
	default:
		gerr(w, 404, "Not Found")
	}
}

func orStr(a, b string) string {
	if a != "" {
		return a
	}
	return b
}

func insertAfter(list []map[string]any, t map[string]any, prev string) []map[string]any {
	if prev == "" {
		return append([]map[string]any{t}, list...)
	}
	for i, x := range list {
		if x["id"] == prev {
			out := append([]map[string]any{}, list[:i+1]...)
			out = append(out, t)
			return append(out, list[i+1:]...)
		}
	}
	return append(list, t)
}

// ----------------------------------------------------------------------------------------------- People

func (s *Server) peopleAPI(w http.ResponseWriter, r *http.Request, _ string, path string) {
	q := strings.ToLower(r.URL.Query().Get("query"))
	res := []map[string]any{}
	for _, p := range s.st().People {
		if q == "" || strings.Contains(strings.ToLower(p["name"]+" "+p["email"]), q) {
			res = append(res, map[string]any{"person": map[string]any{"names": []map[string]string{{"displayName": p["name"]}}, "emailAddresses": []map[string]string{{"value": p["email"]}}}})
		}
	}
	if strings.HasPrefix(path, "/otherContacts") {
		res = nil // "other contacts" start empty in the fake
	}
	jsonOut(w, 200, map[string]any{"results": res})
}

// ----------------------------------------------------------------------------------------------- Drive files (Notes, drive.file)

type dfile struct {
	m         map[string]any
	content   []byte
	revisions [][]byte
	parents   []string
}

func (s *Server) driveFiles(w http.ResponseWriter, r *http.Request, _ string, path string) {
	st := s.st()
	path = strings.TrimPrefix(path, "/drive/v3")
	path = strings.TrimPrefix(path, "/upload/drive/v3")
	upload := strings.Contains(r.URL.Path, "/upload/")
	q := r.URL.Query()
	view := func(f *dfile) map[string]any {
		m := map[string]any{}
		for k, v := range f.m {
			m[k] = v
		}
		m["parents"] = f.parents
		m["size"] = strconv.Itoa(len(f.content))
		return m
	}
	switch {
	case path == "/files" && r.Method == "GET":
		query := q.Get("q")
		items := []map[string]any{}
		ids := make([]string, 0, len(st.drive))
		for id := range st.drive {
			ids = append(ids, id)
		}
		sort.Strings(ids)
		for _, id := range ids {
			f := st.drive[id]
			if driveMatch(f, query) {
				items = append(items, view(f))
			}
		}
		jsonOut(w, 200, map[string]any{"files": items})
	case path == "/files" && r.Method == "POST":
		var meta map[string]any
		var data []byte
		if upload {
			meta, data = multipartBody(r)
		} else {
			meta = readJSON(r)
		}
		id := newID()
		f := &dfile{m: map[string]any{"id": id, "name": str(meta, "name"), "mimeType": orStr(str(meta, "mimeType"), "text/markdown"), "modifiedTime": time.Now().UTC().Format(time.RFC3339), "trashed": false}, content: data}
		if ap, ok := meta["appProperties"].(map[string]any); ok {
			f.m["appProperties"] = ap
		}
		if ps, ok := meta["parents"].([]any); ok {
			for _, p := range ps {
				f.parents = append(f.parents, p.(string))
			}
		}
		if data != nil {
			f.revisions = [][]byte{data}
		}
		st.drive[id] = f
		jsonOut(w, 200, view(f))
	case strings.HasPrefix(path, "/files/"):
		rest := strings.TrimPrefix(path, "/files/")
		id, sub, _ := strings.Cut(rest, "/")
		f := st.drive[id]
		if f == nil {
			gerr(w, 404, "File not found")
			return
		}
		switch {
		case strings.HasPrefix(sub, "revisions"):
			if rid := strings.TrimPrefix(strings.TrimPrefix(sub, "revisions"), "/"); rid != "" {
				n, _ := strconv.Atoi(rid)
				if n < 1 || n > len(f.revisions) {
					gerr(w, 404, "Revision not found")
					return
				}
				_, _ = w.Write(f.revisions[n-1])
				return
			}
			revs := []map[string]any{}
			for i := range f.revisions {
				revs = append(revs, map[string]any{"id": strconv.Itoa(i + 1), "modifiedTime": f.m["modifiedTime"]})
			}
			jsonOut(w, 200, map[string]any{"revisions": revs})
		case r.Method == "GET" && q.Get("alt") == "media":
			w.Header().Set("Content-Type", "text/markdown")
			_, _ = w.Write(f.content)
		case r.Method == "GET":
			jsonOut(w, 200, view(f))
		case r.Method == "PATCH":
			if upload {
				meta, data := multipartBody(r)
				if data != nil {
					f.content = data
					f.revisions = append(f.revisions, data)
				}
				applyMeta(f, meta)
			} else {
				applyMeta(f, readJSON(r))
				for _, p := range strings.Split(q.Get("addParents"), ",") {
					if p != "" {
						f.parents = append(f.parents, p)
					}
				}
			}
			f.m["modifiedTime"] = time.Now().UTC().Format(time.RFC3339)
			jsonOut(w, 200, view(f))
		case r.Method == "DELETE":
			delete(st.drive, id)
			w.WriteHeader(204)
		}
	default:
		gerr(w, 404, "not found")
	}
}

func applyMeta(f *dfile, meta map[string]any) {
	if n := str(meta, "name"); n != "" {
		f.m["name"] = n
	}
	if t, ok := meta["trashed"].(bool); ok {
		f.m["trashed"] = t
	}
	if ap, ok := meta["appProperties"].(map[string]any); ok {
		cur, _ := f.m["appProperties"].(map[string]any)
		if cur == nil {
			cur = map[string]any{}
		}
		for k, v := range ap {
			cur[k] = v
		}
		f.m["appProperties"] = cur
	}
}

// driveMatch implements the handful of q clauses the Notes module uses.
func driveMatch(f *dfile, q string) bool {
	for _, clause := range strings.Split(q, " and ") {
		c := strings.TrimSpace(clause)
		switch {
		case c == "":
		case strings.HasSuffix(c, "in parents"):
			id := strings.Trim(strings.TrimSuffix(c, "in parents"), "' ")
			ok := false
			for _, p := range f.parents {
				ok = ok || p == id
			}
			if !ok {
				return false
			}
		case c == "trashed = false":
			if f.m["trashed"] == true {
				return false
			}
		case c == "trashed = true":
			if f.m["trashed"] != true {
				return false
			}
		case strings.HasPrefix(c, "name = "):
			if f.m["name"] != strings.Trim(strings.TrimPrefix(c, "name = "), "'") {
				return false
			}
		case strings.HasPrefix(c, "mimeType = "):
			if f.m["mimeType"] != strings.Trim(strings.TrimPrefix(c, "mimeType = "), "'") {
				return false
			}
		case strings.HasPrefix(c, "fullText contains "):
			w := strings.ToLower(strings.Trim(strings.TrimPrefix(c, "fullText contains "), "'"))
			if !strings.Contains(strings.ToLower(string(f.content)+" "+str(f.m, "name")), w) {
				return false
			}
		}
	}
	return true
}

// ----------------------------------------------------------------------------------------------- Gmail

type gmsg struct {
	ID, Thread string
	Raw        string
	Labels     map[string]bool
	At         time.Time
}

type mailbox struct {
	email    string
	labels   map[string]map[string]any
	msgs     []*gmsg
	drafts   map[string]*gmsg
	hist     []map[string]any
	histID   int
	filters  []map[string]any
	vacation map[string]any
}

func (st *apiState) box(email string) *mailbox {
	if b := st.boxes[email]; b != nil {
		return b
	}
	b := &mailbox{email: email, labels: map[string]map[string]any{}, drafts: map[string]*gmsg{}, vacation: map[string]any{"enableAutoReply": false}, histID: 1000}
	for _, l := range []string{"INBOX", "SENT", "DRAFT", "TRASH", "SPAM", "STARRED", "IMPORTANT", "UNREAD", "CATEGORY_PROMOTIONS", "CATEGORY_UPDATES"} {
		b.labels[l] = map[string]any{"id": l, "name": l, "type": "system"}
	}
	now := time.Now()
	html := "<html><body><p>Hi, can we <b>kick off</b> the project on Monday?</p><p><a href=\"https://evil.example/login\">https://bank.example/secure</a></p><img src=\"https://tracker.example/pixel.gif\"><script>alert(1)</script></body></html>"
	b.add("t-kickoff", "Dewi Lestari <dewi@client.example>", email, "Project kickoff", html, "text/html", now.Add(-2*time.Hour), []string{"INBOX", "UNREAD", "IMPORTANT"}, nil)
	b.add("t-invoice", "Budi Santoso <budi@client.example>", email, "Invoice 2026-03", "Please find the invoice attached.", "text/plain", now.Add(-26*time.Hour), []string{"INBOX", "STARRED"}, map[string]string{"invoice.pdf": "%PDF-1.4 fake"})
	b.add("t-promo", "Shop <deals@shop.example>", email, "50% off everything", "Big sale this week only", "text/plain", now.Add(-5*time.Hour), []string{"INBOX", "UNREAD", "CATEGORY_PROMOTIONS"}, nil)
	b.add("t-exe", "Unknown <x@spam.example>", email, "Your document", "open the attachment", "text/plain", now.Add(-30*time.Minute), []string{"INBOX", "UNREAD"}, map[string]string{"document.exe": "MZ fake"})
	st.boxes[email] = b
	return b
}

func (b *mailbox) add(thread, from, to, subject, body, ctype string, at time.Time, labels []string, attachments map[string]string) *gmsg {
	id := newID()
	var raw bytes.Buffer
	fmt.Fprintf(&raw, "From: %s\r\nTo: %s\r\nSubject: %s\r\nDate: %s\r\nMessage-ID: <%s@fake>\r\nMIME-Version: 1.0\r\n", from, to, subject, at.Format(time.RFC1123Z), id)
	if len(attachments) == 0 {
		fmt.Fprintf(&raw, "Content-Type: %s; charset=utf-8\r\n\r\n%s", ctype, body)
	} else {
		mw := multipart.NewWriter(&raw)
		fmt.Fprintf(&raw, "Content-Type: multipart/mixed; boundary=%s\r\n\r\n", mw.Boundary())
		h := map[string][]string{"Content-Type": {ctype + "; charset=utf-8"}}
		pw, _ := mw.CreatePart(h)
		_, _ = pw.Write([]byte(body))
		for name, data := range attachments {
			ph := map[string][]string{"Content-Type": {"application/octet-stream; name=\"" + name + "\""}, "Content-Disposition": {"attachment; filename=\"" + name + "\""}, "Content-Transfer-Encoding": {"base64"}}
			aw, _ := mw.CreatePart(ph)
			_, _ = aw.Write([]byte(base64.StdEncoding.EncodeToString([]byte(data))))
		}
		_ = mw.Close()
	}
	m := &gmsg{ID: id, Thread: thread, Raw: raw.String(), Labels: map[string]bool{}, At: at}
	for _, l := range labels {
		m.Labels[l] = true
	}
	b.msgs = append(b.msgs, m)
	b.histID++
	b.hist = append(b.hist, map[string]any{"id": strconv.Itoa(b.histID), "messagesAdded": []map[string]any{{"message": map[string]any{"id": id, "threadId": thread, "labelIds": labelList(m)}}}})
	return m
}

// Deliver puts a message into an account's inbox (e2e: "new mail arrives").
func (s *Server) Deliver(email, from, subject, body string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.st().box(email).add("t-"+newID(), from, email, subject, body, "text/plain", time.Now(), []string{"INBOX", "UNREAD"}, nil)
}

func labelList(m *gmsg) []string {
	out := []string{}
	for l, on := range m.Labels {
		if on {
			out = append(out, l)
		}
	}
	sort.Strings(out)
	return out
}

func (b *mailbox) threadMsgs(id string) []*gmsg {
	var out []*gmsg
	for _, m := range b.msgs {
		if m.Thread == id {
			out = append(out, m)
		}
	}
	return out
}

func parseHeaders(raw string) (mail.Header, string) {
	msg, err := mail.ReadMessage(strings.NewReader(raw))
	if err != nil {
		return mail.Header{}, ""
	}
	b, _ := io.ReadAll(msg.Body)
	return msg.Header, string(b)
}

// payloadOf converts a raw RFC 822 message to Gmail's `payload` structure.
func payloadOf(raw string, full bool) map[string]any {
	msg, err := mail.ReadMessage(strings.NewReader(raw))
	if err != nil {
		return map[string]any{}
	}
	hdrs := []map[string]string{}
	for _, k := range []string{"From", "To", "Cc", "Subject", "Date", "Message-ID", "In-Reply-To", "References"} {
		if v := msg.Header.Get(k); v != "" {
			hdrs = append(hdrs, map[string]string{"name": k, "value": v})
		}
	}
	out := map[string]any{"headers": hdrs, "mimeType": strings.Split(msg.Header.Get("Content-Type"), ";")[0]}
	if !full {
		return out
	}
	ct, params, _ := mime.ParseMediaType(msg.Header.Get("Content-Type"))
	body, _ := io.ReadAll(msg.Body)
	if strings.HasPrefix(ct, "multipart/") {
		out["mimeType"] = ct
		parts := []map[string]any{}
		mr := multipart.NewReader(bytes.NewReader(body), params["boundary"])
		for i := 0; ; i++ {
			p, err := mr.NextPart()
			if err != nil {
				break
			}
			pb, _ := io.ReadAll(p)
			pct, _, _ := mime.ParseMediaType(p.Header.Get("Content-Type"))
			fn := p.FileName()
			part := map[string]any{"partId": strconv.Itoa(i), "mimeType": pct, "filename": fn}
			if fn != "" {
				data := pb
				if dec, err := base64.StdEncoding.DecodeString(string(pb)); err == nil {
					data = dec
				}
				part["body"] = map[string]any{"attachmentId": "att-" + strconv.Itoa(i), "size": len(data)}
			} else {
				part["body"] = map[string]any{"data": base64.URLEncoding.EncodeToString(pb), "size": len(pb)}
			}
			parts = append(parts, part)
		}
		out["parts"] = parts
	} else {
		out["body"] = map[string]any{"data": base64.URLEncoding.EncodeToString(body), "size": len(body)}
	}
	return out
}

func (m *gmsg) json(format string) map[string]any {
	out := map[string]any{"id": m.ID, "threadId": m.Thread, "labelIds": labelList(m), "internalDate": strconv.FormatInt(m.At.UnixMilli(), 10), "sizeEstimate": len(m.Raw)}
	_, body := parseHeaders(m.Raw)
	snip := strings.Join(strings.Fields(stripTags(body)), " ")
	if len(snip) > 120 {
		snip = snip[:120]
	}
	out["snippet"] = snip
	switch format {
	case "raw":
		out["raw"] = base64.URLEncoding.EncodeToString([]byte(m.Raw))
	case "full":
		out["payload"] = payloadOf(m.Raw, true)
	default:
		out["payload"] = payloadOf(m.Raw, false)
	}
	return out
}

func stripTags(s string) string {
	var b strings.Builder
	in := false
	for _, r := range s {
		switch {
		case r == '<':
			in = true
		case r == '>':
			in = false
		case !in:
			b.WriteRune(r)
		}
	}
	return b.String()
}

func (b *mailbox) record(kind string, m *gmsg, labels []string) {
	b.histID++
	b.hist = append(b.hist, map[string]any{"id": strconv.Itoa(b.histID), kind: []map[string]any{{"message": map[string]any{"id": m.ID, "threadId": m.Thread, "labelIds": labelList(m)}, "labelIds": labels}}})
}

// match implements the subset of Gmail search syntax the UI uses.
func (m *gmsg) match(q string, label string) bool {
	hdr, body := parseHeaders(m.Raw)
	hay := strings.ToLower(hdr.Get("From") + " " + hdr.Get("To") + " " + hdr.Get("Subject") + " " + body)
	inTrash, inSpam := m.Labels["TRASH"], m.Labels["SPAM"]
	scoped := label != ""
	if label != "" && !m.Labels[label] {
		return false
	}
	for _, tok := range fields(q) {
		neg := strings.HasPrefix(tok, "-")
		tok = strings.TrimPrefix(tok, "-")
		ok := true
		switch {
		case strings.HasPrefix(tok, "from:"):
			ok = strings.Contains(strings.ToLower(hdr.Get("From")), strings.ToLower(strings.TrimPrefix(tok, "from:")))
		case strings.HasPrefix(tok, "to:"):
			ok = strings.Contains(strings.ToLower(hdr.Get("To")), strings.ToLower(strings.TrimPrefix(tok, "to:")))
		case strings.HasPrefix(tok, "subject:"):
			ok = strings.Contains(strings.ToLower(hdr.Get("Subject")), strings.ToLower(strings.TrimPrefix(tok, "subject:")))
		case tok == "has:attachment":
			ok = strings.Contains(m.Raw, "Content-Disposition: attachment")
		case tok == "is:unread":
			ok = m.Labels["UNREAD"]
		case tok == "is:starred":
			ok = m.Labels["STARRED"]
		case tok == "is:important":
			ok = m.Labels["IMPORTANT"]
		case strings.HasPrefix(tok, "label:"):
			ok = m.Labels[strings.ToUpper(strings.TrimPrefix(tok, "label:"))]
			scoped = true
		case strings.HasPrefix(tok, "in:"):
			v := strings.ToUpper(strings.TrimPrefix(tok, "in:"))
			if v == "ANYWHERE" {
				scoped = true
			} else {
				ok = m.Labels[v]
				scoped = true
			}
		case strings.HasPrefix(tok, "older_than:"), strings.HasPrefix(tok, "newer_than:"):
		default:
			ok = strings.Contains(hay, strings.ToLower(tok))
		}
		if ok == neg {
			return false
		}
	}
	if !scoped && (inTrash || inSpam) {
		return false
	}
	return true
}

func fields(q string) []string {
	var out []string
	var cur strings.Builder
	quote := false
	for _, r := range q {
		switch {
		case r == '"':
			quote = !quote
		case r == ' ' && !quote:
			if cur.Len() > 0 {
				out = append(out, cur.String())
				cur.Reset()
			}
		default:
			cur.WriteRune(r)
		}
	}
	if cur.Len() > 0 {
		out = append(out, cur.String())
	}
	return out
}

func (s *Server) gmail(w http.ResponseWriter, r *http.Request, email, path string) {
	st := s.st()
	b := st.box(email)
	q := r.URL.Query()
	path = strings.TrimPrefix(path, "/users/me")
	switch {
	case path == "/profile":
		threads := map[string]bool{}
		for _, m := range b.msgs {
			threads[m.Thread] = true
		}
		jsonOut(w, 200, map[string]any{"emailAddress": email, "messagesTotal": len(b.msgs), "threadsTotal": len(threads), "historyId": strconv.Itoa(b.histID)})
	case path == "/labels" && r.Method == "GET":
		out := []map[string]any{}
		for _, l := range b.labels {
			out = append(out, l)
		}
		sort.Slice(out, func(i, j int) bool { return str(out[i], "id") < str(out[j], "id") })
		jsonOut(w, 200, map[string]any{"labels": out})
	case path == "/labels" && r.Method == "POST":
		in := readJSON(r)
		in["id"], in["type"] = "Label_"+newID()[:6], "user"
		b.labels[str(in, "id")] = in
		jsonOut(w, 200, in)
	case strings.HasPrefix(path, "/labels/"):
		id := strings.TrimPrefix(path, "/labels/")
		switch r.Method {
		case "DELETE":
			delete(b.labels, id)
			w.WriteHeader(204)
		case "PATCH", "PUT":
			for k, v := range readJSON(r) {
				b.labels[id][k] = v
			}
			jsonOut(w, 200, b.labels[id])
		default:
			l, ok := b.labels[id]
			if !ok {
				jsonOut(w, 404, map[string]any{"error": map[string]any{"code": 404, "message": "not found"}})
				return
			}
			out := map[string]any{}
			for k, v := range l {
				out[k] = v
			}
			threads, unread := map[string]bool{}, map[string]bool{}
			for _, m := range b.msgs {
				if m.Labels[id] {
					threads[m.Thread] = true
					if m.Labels["UNREAD"] {
						unread[m.Thread] = true
					}
				}
			}
			out["threadsTotal"], out["threadsUnread"] = len(threads), len(unread)
			jsonOut(w, 200, out)
		}
	case path == "/threads" && r.Method == "GET":
		seen := map[string]bool{}
		items := []map[string]any{}
		msgs := append([]*gmsg(nil), b.msgs...)
		sort.SliceStable(msgs, func(i, j int) bool { return msgs[i].At.After(msgs[j].At) })
		label := ""
		if ids := q["labelIds"]; len(ids) > 0 {
			label = ids[0]
		}
		for _, m := range msgs {
			if seen[m.Thread] || !m.match(q.Get("q"), label) {
				continue
			}
			seen[m.Thread] = true
			items = append(items, map[string]any{"id": m.Thread, "snippet": m.json("metadata")["snippet"], "historyId": strconv.Itoa(b.histID)})
		}
		max, _ := strconv.Atoi(q.Get("maxResults"))
		if max <= 0 {
			max = 100
		}
		start, _ := strconv.Atoi(q.Get("pageToken"))
		resp := map[string]any{"resultSizeEstimate": len(items)}
		if start > len(items) {
			start = len(items)
		}
		end := start + max
		if end < len(items) {
			resp["nextPageToken"] = strconv.Itoa(end)
		} else {
			end = len(items)
		}
		resp["threads"] = items[start:end]
		jsonOut(w, 200, resp)
	case strings.HasPrefix(path, "/threads/"):
		rest := strings.TrimPrefix(path, "/threads/")
		id, act, _ := strings.Cut(rest, "/")
		ms := b.threadMsgs(id)
		if len(ms) == 0 {
			gerr(w, 404, "Requested entity was not found.")
			return
		}
		switch {
		case act == "modify":
			in := readJSON(r)
			for _, m := range ms {
				applyLabels(m, in)
				b.record("labelsAdded", m, toStrings(in["addLabelIds"]))
			}
			jsonOut(w, 200, map[string]any{"id": id})
		case act == "trash", act == "untrash":
			for _, m := range ms {
				m.Labels["TRASH"] = act == "trash"
				if act == "trash" {
					delete(m.Labels, "INBOX")
				}
				b.record("labelsAdded", m, []string{"TRASH"})
			}
			jsonOut(w, 200, map[string]any{"id": id})
		case r.Method == "DELETE":
			kept := b.msgs[:0]
			for _, m := range b.msgs {
				if m.Thread != id {
					kept = append(kept, m)
				}
			}
			b.msgs = kept
			w.WriteHeader(204)
		default:
			f := q.Get("format")
			arr := make([]map[string]any, 0, len(ms))
			for _, m := range ms {
				arr = append(arr, m.json(f))
			}
			jsonOut(w, 200, map[string]any{"id": id, "historyId": strconv.Itoa(b.histID), "messages": arr})
		}
	case path == "/messages/send" && r.Method == "POST", path == "/drafts/send" && r.Method == "POST":
		in := readJSON(r)
		var m *gmsg
		if path == "/drafts/send" {
			d := b.drafts[str(in, "id")]
			if d == nil {
				gerr(w, 404, "Requested entity was not found.")
				return
			}
			delete(b.drafts, str(in, "id"))
			m = d
		} else {
			raw, _ := base64.URLEncoding.DecodeString(str(in, "raw"))
			m = &gmsg{ID: newID(), Raw: string(raw), Labels: map[string]bool{}, Thread: str(in, "threadId")}
			if m.Thread == "" {
				m.Thread = "t-" + newID()
			}
		}
		m.At = time.Now()
		m.Labels = map[string]bool{"SENT": true}
		b.msgs = append(b.msgs, m)
		b.record("messagesAdded", m, nil)
		s.Sent = append(s.Sent, SentMail{From: email, Raw: m.Raw})
		// Deliver to other fake mailboxes (multi-account).
		hdr, body := parseHeaders(m.Raw)
		if addrs, err := hdr.AddressList("To"); err == nil {
			for _, a := range addrs {
				if other := st.boxes[strings.ToLower(a.Address)]; other != nil && other != b {
					other.add(m.Thread, hdr.Get("From"), a.Address, hdr.Get("Subject"), body, "text/plain", time.Now(), []string{"INBOX", "UNREAD"}, nil)
				}
			}
		}
		jsonOut(w, 200, m.json("minimal"))
	case path == "/messages" && r.Method == "GET":
		label := ""
		if ids := q["labelIds"]; len(ids) > 0 {
			label = ids[0]
		}
		out := []map[string]any{}
		for _, m := range b.msgs {
			if m.match(q.Get("q"), label) {
				out = append(out, map[string]any{"id": m.ID, "threadId": m.Thread})
			}
		}
		jsonOut(w, 200, map[string]any{"messages": out})
	case path == "/messages/batchModify" && r.Method == "POST":
		in := readJSON(r)
		for _, id := range toStrings(in["ids"]) {
			for _, m := range b.msgs {
				if m.ID == id {
					applyLabels(m, in)
				}
			}
		}
		w.WriteHeader(204)
	case path == "/messages/batchDelete":
		in := readJSON(r)
		del := map[string]bool{}
		for _, id := range toStrings(in["ids"]) {
			del[id] = true
		}
		kept := b.msgs[:0]
		for _, m := range b.msgs {
			if !del[m.ID] {
				kept = append(kept, m)
			}
		}
		b.msgs = kept
		w.WriteHeader(204)
	case strings.HasPrefix(path, "/messages/"):
		rest := strings.TrimPrefix(path, "/messages/")
		id, act, _ := strings.Cut(rest, "/")
		var m *gmsg
		for _, x := range b.msgs {
			if x.ID == id {
				m = x
			}
		}
		if m == nil {
			gerr(w, 404, "Requested entity was not found.")
			return
		}
		switch {
		case strings.HasPrefix(act, "attachments/"):
			data := []byte("%PDF-1.4 fake")
			if strings.Contains(m.Raw, ".exe") {
				data = []byte("MZ fake")
			}
			jsonOut(w, 200, map[string]any{"size": len(data), "data": base64.URLEncoding.EncodeToString(data)})
		case act == "modify":
			applyLabels(m, readJSON(r))
			jsonOut(w, 200, m.json("minimal"))
		case act == "trash", act == "untrash":
			m.Labels["TRASH"] = act == "trash"
			jsonOut(w, 200, m.json("minimal"))
		case r.Method == "DELETE":
			kept := b.msgs[:0]
			for _, x := range b.msgs {
				if x.ID != id {
					kept = append(kept, x)
				}
			}
			b.msgs = kept
			w.WriteHeader(204)
		default:
			jsonOut(w, 200, m.json(q.Get("format")))
		}
	case path == "/drafts" && r.Method == "POST":
		in := readJSON(r)
		msg, _ := in["message"].(map[string]any)
		raw, _ := base64.URLEncoding.DecodeString(str(msg, "raw"))
		m := &gmsg{ID: newID(), Raw: string(raw), Labels: map[string]bool{"DRAFT": true}, Thread: "t-" + newID(), At: time.Now()}
		id := "r" + newID()
		b.drafts[id] = m
		jsonOut(w, 200, map[string]any{"id": id, "message": m.json("minimal")})
	case path == "/drafts" && r.Method == "GET":
		items := []map[string]any{}
		for id, d := range b.drafts {
			items = append(items, map[string]any{"id": id, "message": d.json("minimal")})
		}
		jsonOut(w, 200, map[string]any{"drafts": items})
	case strings.HasPrefix(path, "/drafts/"):
		id := strings.TrimPrefix(path, "/drafts/")
		d := b.drafts[id]
		if d == nil {
			gerr(w, 404, "Requested entity was not found.")
			return
		}
		switch r.Method {
		case "PUT":
			in := readJSON(r)
			msg, _ := in["message"].(map[string]any)
			raw, _ := base64.URLEncoding.DecodeString(str(msg, "raw"))
			d.Raw = string(raw)
			jsonOut(w, 200, map[string]any{"id": id, "message": d.json("minimal")})
		case "DELETE":
			delete(b.drafts, id)
			w.WriteHeader(204)
		default:
			jsonOut(w, 200, map[string]any{"id": id, "message": d.json("full")})
		}
	case path == "/history":
		start, _ := strconv.Atoi(q.Get("startHistoryId"))
		if start != 0 && start < b.histID-500 {
			gerr(w, 404, "History too old")
			return
		}
		out := []map[string]any{}
		for _, h := range b.hist {
			if n, _ := strconv.Atoi(str(h, "id")); n > start {
				out = append(out, h)
			}
		}
		resp := map[string]any{"historyId": strconv.Itoa(b.histID)}
		if len(out) > 0 {
			resp["history"] = out
		}
		jsonOut(w, 200, resp)
	case path == "/settings/filters" && r.Method == "GET":
		jsonOut(w, 200, map[string]any{"filter": b.filters})
	case path == "/settings/filters" && r.Method == "POST":
		in := readJSON(r)
		in["id"] = "f" + newID()[:6]
		b.filters = append(b.filters, in)
		jsonOut(w, 200, in)
	case strings.HasPrefix(path, "/settings/filters/"):
		id := strings.TrimPrefix(path, "/settings/filters/")
		for i, f := range b.filters {
			if f["id"] == id {
				if r.Method == "DELETE" {
					b.filters = append(b.filters[:i], b.filters[i+1:]...)
					w.WriteHeader(204)
				} else {
					jsonOut(w, 200, f)
				}
				return
			}
		}
		gerr(w, 404, "Requested entity was not found.")
	case path == "/settings/sendAs":
		jsonOut(w, 200, map[string]any{"sendAs": []map[string]any{{"sendAsEmail": email, "displayName": "Alfath", "isPrimary": true, "signature": "<div>--<br>Alfath</div>"}, {"sendAsEmail": "hello@alfath.id", "displayName": "Alfath Studio", "signature": "Studio"}}})
	case strings.HasPrefix(path, "/settings/sendAs/"):
		jsonOut(w, 200, readJSON(r))
	case path == "/settings/vacation":
		if r.Method == "PUT" {
			b.vacation = readJSON(r)
		}
		jsonOut(w, 200, b.vacation)
	case strings.HasPrefix(path, "/settings/"):
		jsonOut(w, 200, map[string]any{})
	default:
		gerr(w, 404, "not found")
	}
}

func toStrings(v any) []string {
	var out []string
	if a, ok := v.([]any); ok {
		for _, x := range a {
			if s, ok := x.(string); ok {
				out = append(out, s)
			}
		}
	}
	return out
}

func applyLabels(m *gmsg, in map[string]any) {
	for _, l := range toStrings(in["addLabelIds"]) {
		m.Labels[l] = true
	}
	for _, l := range toStrings(in["removeLabelIds"]) {
		delete(m.Labels, l)
	}
}

// LastWatch returns the active Calendar push channel (id, address, token) or nils.
func (s *Server) LastWatch() (id, address, token string, ok bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	w := s.st().watch
	if w == nil {
		return "", "", "", false
	}
	return w["id"], w["address"], w["token"], true
}

// SentMail is a message sent through the fake Gmail.
type SentMail struct{ From, Raw string }
