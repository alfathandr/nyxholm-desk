// Package events is a tiny in-process pub/sub used to push realtime events (WhatsApp, GitHub) to the browser over SSE.
// Nothing is persisted: a missed event is recovered by the client reloading from the source of truth.
package events

import (
	"encoding/json"
	"sync"
)

// Event is one message. Data is JSON.
type Event struct {
	Type string          `json:"type"`
	Data json.RawMessage `json:"data"`
}

// Hub fans events out to subscribers; slow subscribers drop events instead of blocking publishers.
type Hub struct {
	mu   sync.Mutex
	subs map[chan Event]struct{}
}

// New returns an empty Hub.
func New() *Hub { return &Hub{subs: map[chan Event]struct{}{}} }

// Subscribe returns a channel and a function that must be called to unsubscribe.
func (h *Hub) Subscribe() (<-chan Event, func()) {
	ch := make(chan Event, 64)
	h.mu.Lock()
	h.subs[ch] = struct{}{}
	h.mu.Unlock()
	return ch, func() {
		h.mu.Lock()
		if _, ok := h.subs[ch]; ok {
			delete(h.subs, ch)
			close(ch)
		}
		h.mu.Unlock()
	}
}

// Publish sends to every subscriber without blocking.
func (h *Hub) Publish(typ string, data json.RawMessage) {
	h.mu.Lock()
	defer h.mu.Unlock()
	for ch := range h.subs {
		select {
		case ch <- Event{Type: typ, Data: data}:
		default:
		}
	}
}

// Subscribers is the number of open streams (tests, status).
func (h *Hub) Subscribers() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return len(h.subs)
}
