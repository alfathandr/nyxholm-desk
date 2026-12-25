package server

import (
	"context"
	"strings"
	"testing"
	"time"
)

func TestAlertEmailGoesThroughGmailWithCooldown(t *testing.T) {
	h := newHarness(t, true)
	va, access := h.onboard()
	h.fake.PerAccount = true
	h.feat.GAPI.Bases = map[string]string{"gmail": h.fake.URL + "/gmail/v1"}
	ctx := context.Background()
	m := newAlertMailer(h.feat.Ints, h.feat.GAPI, "alfathandr@gmail.com")
	m.db = h.feat.St.DB
	if err := m.Send(ctx, "Disk full", "x"); err == nil {
		t.Fatal("without a Gmail account the send must fail visibly")
	}
	h.connect(access, h.stepUp(va, access), "mail", "b", "alfathandr@gmail.com")
	now := time.Now()
	m.now = func() time.Time { return now }
	if err := m.Send(ctx, "Disk full\r\nBcc: evil@x.y", "root is 95% full"); err != nil {
		t.Fatalf("send: %v", err)
	}
	now = now.Add(6 * time.Hour)
	if err := m.Send(ctx, "Disk full\r\nBcc: evil@x.y", "again"); err != nil {
		t.Fatal(err)
	}
	if len(h.fake.Sent) != 1 {
		t.Fatalf("daily cooldown must suppress the repeat within 24h: %d sent", len(h.fake.Sent))
	}
	// Simulate a gateway restart: a fresh alertMailer backed by the same DB still suppresses within 24h.
	restarted := newAlertMailer(h.feat.Ints, h.feat.GAPI, "alfathandr@gmail.com")
	restarted.db = h.feat.St.DB
	restarted.now = func() time.Time { return now }
	if err := restarted.Send(ctx, "Disk full\r\nBcc: evil@x.y", "after restart"); err != nil {
		t.Fatal(err)
	}
	if len(h.fake.Sent) != 1 {
		t.Fatalf("persisted daily cooldown must survive restart: %d sent", len(h.fake.Sent))
	}
	raw := h.fake.Sent[0].Raw
	if strings.Contains(raw, "Bcc:") && strings.Contains(raw, "\r\nBcc:") {
		t.Fatal("header injection through the subject")
	}
	now = now.Add(19 * time.Hour) // 25h total since first send
	if err := restarted.Send(ctx, "Disk full\r\nBcc: evil@x.y", "next day"); err != nil || len(h.fake.Sent) != 2 {
		t.Fatalf("after 24h cooldown it is sent again: %v %d", err, len(h.fake.Sent))
	}
}
