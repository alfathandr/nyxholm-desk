package gapi

import "testing"

func TestAllowlist(t *testing.T) {
	type c struct {
		product, method, path string
		ok, su                bool
	}
	cases := []c{
		{Calendar, "GET", "/users/me/calendarList", true, false},
		{Calendar, "POST", "/calendars/primary/events", true, false},
		{Calendar, "DELETE", "/calendars/primary/events/abc123", true, false},
		{Calendar, "DELETE", "/calendars/primary", false, false}, // deleting a calendar is not offered
		{Calendar, "POST", "/calendars", false, false},
		{Calendar, "GET", "/calendars/x/acl", false, false},
		{Tasks, "POST", "/lists/@default/tasks/abc/move", true, false},
		{Tasks, "DELETE", "/users/@me/lists/abc", true, false},
		{Drive, "GET", "/files", true, false},
		{Drive, "DELETE", "/files/abc", true, false},
		{Drive, "GET", "/about", false, false},
		{Drive, "POST", "/files/abc/permissions", false, false}, // no sharing
		{Upload, "POST", "/files", true, false},
		{Gmail, "GET", "/users/me/threads", true, false},
		{Gmail, "POST", "/users/me/messages/send", true, false},
		{Gmail, "POST", "/users/me/messages/abc/modify", true, false},
		{Gmail, "DELETE", "/users/me/messages/abc", true, true},
		{Gmail, "DELETE", "/users/me/threads/abc", true, true},
		{Gmail, "POST", "/users/me/messages/batchDelete", true, true},
		{Gmail, "POST", "/users/me/messages/batchModify", true, false},
		{Gmail, "GET", "/users/me/settings/filters", true, false},
		{Gmail, "POST", "/users/me/settings/delegates", false, false},
		{Gmail, "PUT", "/users/me/settings/autoForwarding", false, false},
		{Gmail, "POST", "/users/me/watch", true, false}, // Pub/Sub push registration (MAIL-04)
		{Gmail, "POST", "/users/me/stop", true, false},
		{Gmail, "GET", "/users/me/watch", false, false},
		{Gmail, "GET", "/users/someone/threads", false, false},
		{Gmail, "GET", "/users/me/../../x", false, false},
		{People, "GET", "/people:searchContacts", true, false},
		{People, "DELETE", "/people/me/connections", false, false},
		{"unknown", "GET", "/x", false, false},
	}
	for _, x := range cases {
		ok, su := Match(x.product, x.method, x.path)
		if ok != x.ok || su != x.su {
			t.Errorf("%s %s %s: got (%v,%v) want (%v,%v)", x.product, x.method, x.path, ok, su, x.ok, x.su)
		}
	}
	if AccountKind(Calendar) != "primary" || AccountKind(Upload) != "primary" || AccountKind(Gmail) != "mail" || AccountKind(People) != "mail" {
		t.Error("account kinds")
	}
}
