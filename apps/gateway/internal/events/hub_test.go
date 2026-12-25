package events

import (
	"encoding/json"
	"testing"
	"time"
)

func TestHubFanOutAndUnsubscribe(t *testing.T) {
	h := New()
	a, cancelA := h.Subscribe()
	b, cancelB := h.Subscribe()
	h.Publish("x", json.RawMessage(`{"n":1}`))
	for _, ch := range []<-chan Event{a, b} {
		select {
		case e := <-ch:
			if e.Type != "x" || string(e.Data) != `{"n":1}` {
				t.Fatalf("bad event %+v", e)
			}
		case <-time.After(time.Second):
			t.Fatal("event not delivered")
		}
	}
	cancelA()
	cancelA() // idempotent
	if h.Subscribers() != 1 {
		t.Fatalf("subscribers = %d", h.Subscribers())
	}
	cancelB()
	h.Publish("y", nil) // no subscribers: must not panic or block
}

func TestHubSlowSubscriberDoesNotBlock(t *testing.T) {
	h := New()
	_, cancel := h.Subscribe()
	defer cancel()
	done := make(chan struct{})
	go func() {
		for i := 0; i < 500; i++ {
			h.Publish("spam", nil)
		}
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("publisher blocked by a slow subscriber")
	}
}
