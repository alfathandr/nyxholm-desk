package auth

import (
	"context"
	"errors"
	"strings"
	"testing"
)

func TestPasswordHashDefaultCostAndMismatch(t *testing.T) {
	p := NewPasswords(Cost{})
	hash, err := p.Hash(context.Background(), "kata sandi panjang")
	if err != nil || !strings.HasPrefix(hash, "$argon2id$v=19$m=65536,t=3,p=1$") {
		t.Fatalf("hash %q: %v", hash, err)
	}
	if !matches(hash, "kata sandi panjang") || matches(hash, "kata sandi panjanG") || matches(hash, "") {
		t.Fatal("comparison is wrong")
	}
	if again, _ := p.Hash(context.Background(), "kata sandi panjang"); again == hash {
		t.Fatal("every hash needs its own salt")
	}
}

func TestPasswordLengthCountsCharacters(t *testing.T) {
	p := NewPasswords(Cost{MemoryKiB: 64, Passes: 1})
	for pass, ok := range map[string]bool{
		strings.Repeat("a", 11): false, strings.Repeat("a", 12): true, strings.Repeat("é", 11): false, strings.Repeat("é", 12): true,
		strings.Repeat("a", 128): true, strings.Repeat("a", 129): false, "": false,
	} {
		if _, err := p.Hash(context.Background(), pass); (err == nil) != ok || (!ok && !errors.Is(err, ErrPasswordLength)) {
			t.Errorf("%d characters: %v", len([]rune(pass)), err)
		}
	}
}

func TestBrokenHashNeverMatches(t *testing.T) {
	for _, h := range []string{"", "x", "$argon2id$v=19$m=64,t=0,p=1$AAAA$AAAA", "$argon2i$v=19$m=64,t=1,p=1$AAAA$AAAA", "$argon2id$v=19$m=64,t=1,p=1$AAAA$", "$argon2id$$$$"} {
		if matches(h, "") || matches(h, "x") {
			t.Errorf("%q matched", h)
		}
	}
}

func TestIPv6IsCountedPerSubnet(t *testing.T) {
	if ipKey("2001:db8:1:2:3::1") != ipKey("2001:db8:1:2:ffff::9") || ipKey("2001:db8:1:2::1") == ipKey("2001:db8:1:3::1") {
		t.Fatal("IPv6 must be grouped by /64")
	}
	if ipKey("203.0.113.1") == ipKey("203.0.113.2") {
		t.Fatal("IPv4 addresses are counted one by one")
	}
}
