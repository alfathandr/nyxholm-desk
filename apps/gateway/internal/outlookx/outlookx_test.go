package outlookx_test

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/crypto"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/integrations"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/outlookx"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

func newTestEnv(t *testing.T) (*store.Store, *crypto.Envelope, *integrations.Service) {
	t.Helper()
	st, err := store.Open(context.Background(), filepath.Join(t.TempDir(), "test.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	kek := make([]byte, 32)
	_, _ = rand.Read(kek)
	env, err := crypto.NewEnvelope(kek)
	if err != nil {
		t.Fatal(err)
	}
	return st, env, integrations.New(st, env)
}

func TestConfigOAuthAndGraphMail(t *testing.T) {
	ctx := context.Background()
	st, env, ints := newTestEnv(t)

	var (
		mu            sync.Mutex
		sentMIME      string
		patchedBody   map[string]any
		movedDest     string
		deletedIDs    []string
		revokeNextTok bool
	)

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case strings.HasSuffix(r.URL.Path, "/oauth2/v2.0/token"):
			_ = r.ParseForm()
			mu.Lock()
			rev := revokeNextTok
			mu.Unlock()
			if rev {
				w.WriteHeader(http.StatusBadRequest)
				_ = json.NewEncoder(w).Encode(map[string]string{"error": "invalid_grant"})
				return
			}
			gt := r.Form.Get("grant_type")
			if gt == "authorization_code" {
				if r.Form.Get("code_verifier") == "" || r.Form.Get("code") != "code-123" {
					w.WriteHeader(http.StatusBadRequest)
					return
				}
				_ = json.NewEncoder(w).Encode(map[string]any{
					"access_token":  "tok-initial",
					"refresh_token": "ref-initial",
					"expires_in":    3600,
					"scope":         "offline_access User.Read Mail.ReadWrite Mail.Send Contacts.Read",
				})
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"access_token":  "tok-refreshed",
				"refresh_token": "ref-rotated",
				"expires_in":    3600,
			})
		case r.URL.Path == "/v1.0/me":
			_ = json.NewEncoder(w).Encode(map[string]string{
				"mail":        "User@Outlook.com",
				"displayName": "Nyx User",
			})
		case r.URL.Path == "/v1.0/me/mailFolders" && r.Method == http.MethodGet:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"value": []map[string]any{
					{"id": "fid-inbox", "displayName": "Inbox", "unreadItemCount": 3},
					{"id": "fid-sent", "displayName": "Sent Items", "unreadItemCount": 0},
					{"id": "fid-work", "displayName": "Work", "unreadItemCount": 1},
					{"id": "fid-outbox", "displayName": "Outbox", "unreadItemCount": 0},
				},
			})
		case r.URL.Path == "/v1.0/me/mailFolders" && r.Method == http.MethodPost:
			var in map[string]string
			_ = json.NewDecoder(r.Body).Decode(&in)
			_ = json.NewEncoder(w).Encode(map[string]any{"id": "fid-new", "displayName": in["displayName"]})
		case r.URL.Path == "/v1.0/me/mailFolders/inbox":
			_ = json.NewEncoder(w).Encode(map[string]any{"id": "fid-inbox", "displayName": "Inbox", "unreadItemCount": 3})
		case r.URL.Path == "/v1.0/me/mailFolders/sentitems":
			_ = json.NewEncoder(w).Encode(map[string]any{"id": "fid-sent", "displayName": "Sent Items"})
		case strings.HasPrefix(r.URL.Path, "/v1.0/me/mailFolders/") && strings.HasSuffix(r.URL.Path, "/messages"):
			_ = json.NewEncoder(w).Encode(map[string]any{
				"value": []map[string]any{
					{"id": "m1", "conversationId": "conv-1", "receivedDateTime": "2026-11-25T10:00:00Z"},
					{"id": "m2", "conversationId": "conv-1", "receivedDateTime": "2026-11-25T10:05:00Z"},
					{"id": "m3", "conversationId": "conv-2", "receivedDateTime": "2026-11-25T09:00:00Z"},
				},
				"@odata.nextLink": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?$skiptoken=next123",
			})
		case r.URL.Path == "/v1.0/me/messages" && r.Method == http.MethodGet:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"value": []map[string]any{
					{
						"id":                "m1",
						"conversationId":    "conv-1",
						"subject":           "Project Update",
						"bodyPreview":       "Hello from Outlook",
						"receivedDateTime":  "2026-11-25T10:00:00Z",
						"isRead":            false,
						"hasAttachments":    true,
						"parentFolderId":    "fid-inbox",
						"internetMessageId": "<m1@outlook.com>",
						"from":              map[string]any{"emailAddress": map[string]string{"name": "Alice", "address": "alice@contoso.com"}},
						"toRecipients":      []map[string]any{{"emailAddress": map[string]string{"name": "Nyx", "address": "user@outlook.com"}}},
						"flag":              map[string]string{"flagStatus": "flagged"},
						"body":              map[string]string{"contentType": "html", "content": "<p>Hello from Outlook</p>"},
					},
				},
			})
		case r.URL.Path == "/v1.0/me/messages/m1/attachments":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"value": []map[string]any{
					{"@odata.type": "#microsoft.graph.fileAttachment", "id": "att-1", "name": "report.pdf", "contentType": "application/pdf", "size": 12, "isInline": false},
				},
			})
		case r.URL.Path == "/v1.0/me/messages/m1/attachments/att-1":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"contentBytes": base64.StdEncoding.EncodeToString([]byte("pdf-contents")),
				"contentType":  "application/pdf",
			})
		case r.URL.Path == "/v1.0/me/messages/m1" && r.Method == http.MethodPatch:
			mu.Lock()
			_ = json.NewDecoder(r.Body).Decode(&patchedBody)
			mu.Unlock()
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{}`))
		case r.URL.Path == "/v1.0/me/messages/m1/move" && r.Method == http.MethodPost:
			var in map[string]string
			_ = json.NewDecoder(r.Body).Decode(&in)
			mu.Lock()
			movedDest = in["destinationId"]
			mu.Unlock()
			w.WriteHeader(http.StatusCreated)
			_, _ = w.Write([]byte(`{}`))
		case r.URL.Path == "/v1.0/me/messages/m1" && r.Method == http.MethodDelete:
			mu.Lock()
			deletedIDs = append(deletedIDs, "m1")
			mu.Unlock()
			w.WriteHeader(http.StatusNoContent)
		case r.URL.Path == "/v1.0/me/contacts":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"value": []map[string]any{
					{"displayName": "Bob Smith", "emailAddresses": []map[string]string{{"address": "bob@outlook.com"}}},
				},
			})
		case r.URL.Path == "/v1.0/me/sendMail":
			b, _ := io.ReadAll(r.Body)
			mu.Lock()
			sentMIME = string(b)
			mu.Unlock()
			w.WriteHeader(http.StatusAccepted)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	svc := outlookx.New(st.DB, env, ints, srv.Client(), "https://app.example.com/v1/integrations/microsoft/callback")
	svc.AuthBase = srv.URL
	svc.GraphBase = srv.URL + "/v1.0"

	// 1. Unconfigured initially.
	if st0 := svc.ConfigStatus(ctx); st0.Configured || st0.Source != "none" {
		t.Fatalf("expected unconfigured, got %+v", st0)
	}
	if _, err := svc.StartOAuth(ctx, ""); !errors.Is(err, outlookx.ErrUnconfigured) {
		t.Fatalf("expected ErrUnconfigured, got %v", err)
	}

	// 2. Save config KEK-encrypted in mail_kv.
	st1, err := svc.SaveConfig(ctx, outlookx.SaveConfigInput{ClientID: "ms-client-id", ClientSecret: "ms-secret", Tenant: "common"})
	if err != nil {
		t.Fatal(err)
	}
	if !st1.Configured || !st1.HasSecret || st1.Source != "saved" || st1.ClientID != "ms-client-id" {
		t.Fatalf("unexpected config status: %+v", st1)
	}

	// 3. Start + Complete PKCE OAuth.
	authURL, err := svc.StartOAuth(ctx, "user@outlook.com")
	if err != nil {
		t.Fatal(err)
	}
	u, err := url.Parse(authURL)
	if err != nil {
		t.Fatal(err)
	}
	state := u.Query().Get("state")
	if state == "" || u.Query().Get("code_challenge") == "" {
		t.Fatalf("missing state or PKCE challenge in %s", authURL)
	}
	res, err := svc.CompleteOAuth(ctx, "code-123", state)
	if err != nil {
		t.Fatal(err)
	}
	if res.Email != "user@outlook.com" || res.AccountID == "" {
		t.Fatalf("unexpected complete result: %+v", res)
	}
	// State must be single-use.
	if _, err := svc.CompleteOAuth(ctx, "code-123", state); !errors.Is(err, outlookx.ErrState) {
		t.Fatalf("expected ErrState on replay, got %v", err)
	}

	// 4. Profile & Folders.
	prof, err := svc.Profile(ctx, res.AccountID)
	if err != nil || prof.EmailAddress != "user@outlook.com" || prof.ThreadsUnread != 3 {
		t.Fatalf("unexpected profile: %+v err=%v", prof, err)
	}
	labels, err := svc.ListFolders(ctx, res.AccountID)
	if err != nil {
		t.Fatal(err)
	}
	foundInbox, foundWork := false, false
	for _, l := range labels {
		if l.ID == "INBOX" && l.ThreadsUnread == 3 {
			foundInbox = true
		}
		if l.ID == "fid-work" && l.Type == "user" {
			foundWork = true
		}
		if strings.EqualFold(l.Name, "Outbox") {
			t.Fatalf("internal Outbox folder should be hidden")
		}
	}
	if !foundInbox || !foundWork {
		t.Fatalf("expected INBOX and Work folders, got %+v", labels)
	}

	// 5. Create folder.
	created, err := svc.CreateFolder(ctx, res.AccountID, "Clients")
	if err != nil || created.ID != "fid-new" {
		t.Fatalf("create folder failed: %+v err=%v", created, err)
	}

	// 6. List threads (deduplicated) + GetThread (full with attachments).
	list, err := svc.ListThreads(ctx, res.AccountID, "INBOX", "", "", 25)
	if err != nil || len(list.Threads) != 2 || list.NextPageToken != "st:next123" {
		t.Fatalf("unexpected list: %+v err=%v", list, err)
	}
	tv, err := svc.GetThread(ctx, res.AccountID, "conv-1", true)
	if err != nil {
		t.Fatal(err)
	}
	if tv.Subject != "Project Update" || !tv.Unread || !tv.Starred || !tv.HasAttachment || len(tv.Messages) != 1 || len(tv.Messages[0].Attachments) != 1 {
		t.Fatalf("unexpected thread view: %+v", tv)
	}
	attBytes, ct, err := svc.AttachmentBytes(ctx, res.AccountID, "m1", "att-1")
	if err != nil || string(attBytes) != "pdf-contents" || ct != "application/pdf" {
		t.Fatalf("unexpected attachment: %q %q err=%v", string(attBytes), ct, err)
	}

	// 7. ModifyThread (mark read + archive), TrashThread, DeleteThreadForever.
	if err := svc.ModifyThread(ctx, res.AccountID, "conv-1", nil, []string{"UNREAD", "INBOX"}); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	if patchedBody["isRead"] != true || movedDest != "archive" {
		t.Fatalf("unexpected modify: patch=%+v dest=%q", patchedBody, movedDest)
	}
	mu.Unlock()
	if err := svc.TrashThread(ctx, res.AccountID, "conv-1"); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	if movedDest != "deleteditems" {
		t.Fatalf("expected deleteditems, got %q", movedDest)
	}
	mu.Unlock()
	if err := svc.DeleteThreadForever(ctx, res.AccountID, "conv-1"); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	if len(deletedIDs) != 1 || deletedIDs[0] != "m1" {
		t.Fatalf("expected m1 deleted, got %+v", deletedIDs)
	}
	mu.Unlock()

	// 8. Contacts & SendMIME.
	contacts, err := svc.SearchContacts(ctx, res.AccountID, "bob")
	if err != nil || len(contacts) != 1 || contacts[0].Email != "bob@outlook.com" {
		t.Fatalf("unexpected contacts: %+v err=%v", contacts, err)
	}
	rawMIME := "From: user@outlook.com\r\nTo: bob@outlook.com\r\nSubject: Hi\r\n\r\nHello!"
	rawB64URL := base64.RawURLEncoding.EncodeToString([]byte(rawMIME))
	if err := svc.SendMIME(ctx, res.AccountID, rawB64URL); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	decodedSent, err := base64.StdEncoding.DecodeString(sentMIME)
	mu.Unlock()
	if err != nil || string(decodedSent) != rawMIME {
		t.Fatalf("unexpected sent MIME: %q err=%v", string(decodedSent), err)
	}
}
