package auth

import (
	"context"
	"errors"
	"testing"
	"time"
)

func newSessions(t *testing.T) (*Sessions, *time.Time) {
	t.Helper()
	tk := newTokens(t, 7)
	s := NewSessions(memStore(t), tk)
	now := time.Now()
	clock := func() time.Time { return now }
	s.now, tk.now = clock, clock
	return s, &now
}

func TestCreateAndAuthenticate(t *testing.T) {
	ctx := context.Background()
	s, _ := newSessions(t)
	is, err := s.Create(ctx, "MacBook · Chrome", "203.0.113.5", "ID", "")
	if err != nil {
		t.Fatal(err)
	}
	sess, err := s.Authenticate(ctx, is.AccessToken)
	if err != nil || sess.ID != is.SessionID || sess.DeviceLabel != "MacBook · Chrome" {
		t.Fatalf("auth: %v %+v", err, sess)
	}
	if _, err := s.Authenticate(ctx, "garbage"); !errors.Is(err, ErrToken) {
		t.Fatal("garbage must be ErrToken")
	}
}

func TestRefreshRotatesAndOldTokenIsRejectedAsReuse(t *testing.T) {
	ctx := context.Background()
	s, now := newSessions(t)
	first, _ := s.Create(ctx, "d", "1.1.1.1", "", "")

	second, err := s.Refresh(ctx, first.RefreshToken, "1.1.1.1")
	if err != nil || second.RefreshToken == first.RefreshToken || second.SessionID != first.SessionID {
		t.Fatalf("rotate: %v", err)
	}
	// Within the grace window the old token is a race, not theft.
	if _, err := s.Refresh(ctx, first.RefreshToken, "1.1.1.1"); !errors.Is(err, ErrRefreshRace) {
		t.Fatalf("grace replay must be ErrRefreshRace, got %v", err)
	}
	if _, err := s.Authenticate(ctx, second.AccessToken); err != nil {
		t.Fatal("race must not revoke the session")
	}
	// After the grace window the same replay is theft: whole family revoked, including the NEW token.
	*now = now.Add(time.Minute)
	if _, err := s.Refresh(ctx, first.RefreshToken, "9.9.9.9"); !errors.Is(err, ErrReuseDetected) {
		t.Fatalf("replay must be ErrReuseDetected, got %v", err)
	}
	if _, err := s.Refresh(ctx, second.RefreshToken, "1.1.1.1"); !errors.Is(err, ErrInvalidRefresh) {
		t.Fatalf("legit token of a revoked family must fail, got %v", err)
	}
	if _, err := s.Authenticate(ctx, second.AccessToken); !errors.Is(err, ErrNoSession) {
		t.Fatalf("access token of revoked session must fail, got %v", err)
	}
}

func TestRefreshRejectsUnknownEmptyExpiredAndRevoked(t *testing.T) {
	ctx := context.Background()
	s, now := newSessions(t)
	if _, err := s.Refresh(ctx, "", "ip"); !errors.Is(err, ErrInvalidRefresh) {
		t.Fatal("empty")
	}
	if _, err := s.Refresh(ctx, "nope", "ip"); !errors.Is(err, ErrInvalidRefresh) {
		t.Fatal("unknown")
	}
	a, _ := s.Create(ctx, "d", "ip", "", "")
	b, _ := s.Create(ctx, "d2", "ip", "", "")
	if ok, err := s.Revoke(ctx, a.SessionID); err != nil || !ok {
		t.Fatal("revoke")
	}
	if ok, _ := s.Revoke(ctx, a.SessionID); ok {
		t.Fatal("double revoke must report false")
	}
	if _, err := s.Refresh(ctx, a.RefreshToken, "ip"); !errors.Is(err, ErrInvalidRefresh) {
		t.Fatal("revoked")
	}
	*now = now.Add(RefreshTTL + time.Hour)
	if _, err := s.Refresh(ctx, b.RefreshToken, "ip"); !errors.Is(err, ErrInvalidRefresh) {
		t.Fatal("expired")
	}
}

func TestRefreshIsSliding(t *testing.T) {
	ctx := context.Background()
	s, now := newSessions(t)
	is, _ := s.Create(ctx, "d", "ip", "", "")
	*now = now.Add(6 * 24 * time.Hour)
	r, err := s.Refresh(ctx, is.RefreshToken, "ip")
	if err != nil {
		t.Fatal(err)
	}
	*now = now.Add(6 * 24 * time.Hour) // 12 days after creation, but only 6 since last use
	if _, err := s.Refresh(ctx, r.RefreshToken, "ip"); err != nil {
		t.Fatalf("sliding window must keep the session alive: %v", err)
	}
}

func TestRememberedSessionHasFixedThirtyDayExpiry(t *testing.T) {
	ctx := context.Background()
	s, now := newSessions(t)
	first, err := s.create(ctx, "remembered browser", "ip", "", "", true)
	if err != nil {
		t.Fatal(err)
	}
	want := now.Add(30 * 24 * time.Hour).Unix()
	if first.RefreshExpiry.Unix() != want {
		t.Fatalf("initial expiry: got %d, want %d", first.RefreshExpiry.Unix(), want)
	}
	*now = now.Add(29 * 24 * time.Hour)
	next, err := s.Refresh(ctx, first.RefreshToken, "ip")
	if err != nil {
		t.Fatal(err)
	}
	if next.SessionID != first.SessionID || next.RefreshExpiry.Unix() != want {
		t.Fatal("rotation must keep the same session and expiry")
	}
	*now = time.Unix(want, 0)
	if _, err := s.Refresh(ctx, next.RefreshToken, "ip"); !errors.Is(err, ErrInvalidRefresh) {
		t.Fatalf("remembered sessions must expire: %v", err)
	}
}

func TestRevokeAllExceptAndList(t *testing.T) {
	ctx := context.Background()
	s, _ := newSessions(t)
	a, _ := s.Create(ctx, "a", "ip", "", "")
	b, _ := s.Create(ctx, "b", "ip", "", "")
	c, _ := s.Create(ctx, "c", "ip", "", "")
	if l, _ := s.List(ctx); len(l) != 3 {
		t.Fatal("3 active")
	}
	if err := s.RevokeAllExcept(ctx, b.SessionID); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Authenticate(ctx, b.AccessToken); err != nil {
		t.Fatal("kept session must survive")
	}
	for _, x := range []*Issued{a, c} {
		if _, err := s.Authenticate(ctx, x.AccessToken); err == nil {
			t.Fatal("others must be revoked")
		}
	}
	if err := s.RevokeAllExcept(ctx, ""); err != nil {
		t.Fatal(err)
	}
	if l, _ := s.List(ctx); len(l) != 0 {
		t.Fatal("all revoked")
	}
}

func TestPruneKeepsRecentUsedHashes(t *testing.T) {
	ctx := context.Background()
	s, now := newSessions(t)
	is, _ := s.Create(ctx, "d", "ip", "", "")
	_, _ = s.Refresh(ctx, is.RefreshToken, "ip")
	if err := s.Prune(ctx); err != nil {
		t.Fatal(err)
	}
	*now = now.Add(time.Minute)
	if _, err := s.Refresh(ctx, is.RefreshToken, "ip"); !errors.Is(err, ErrReuseDetected) {
		t.Fatal("recent used hash must survive prune so reuse is still detected")
	}
}

func TestConstantTimeEqual(t *testing.T) {
	if !ConstantTimeEqual("a", "a") || ConstantTimeEqual("a", "b") {
		t.Fatal("ConstantTimeEqual")
	}
}

func TestOneRefreshTokenUsedTogetherRotatesOnce(t *testing.T) {
	s, _ := newSessions(t)
	ctx := context.Background()
	first, err := s.Create(ctx, "d", "1.1.1.1", "ID", "")
	if err != nil {
		t.Fatal(err)
	}
	type result struct {
		next *Issued
		err  error
	}
	results := make(chan result, 6)
	start := make(chan struct{})
	for range cap(results) {
		go func() {
			<-start
			next, err := s.Refresh(ctx, first.RefreshToken, "1.1.1.1")
			results <- result{next, err}
		}()
	}
	close(start)
	var winner *Issued
	for range cap(results) {
		switch r := <-results; {
		case r.err == nil && winner == nil:
			winner = r.next
		case r.err == nil:
			t.Fatal("two requests rotated the same token")
		case !errors.Is(r.err, ErrRefreshRace):
			t.Fatalf("err = %v, want ErrRefreshRace", r.err)
		}
	}
	if winner == nil {
		t.Fatal("no request got a new token")
	}
	if _, err := s.Refresh(ctx, winner.RefreshToken, "1.1.1.1"); err != nil {
		t.Fatalf("the new token must work: %v", err)
	}
}
