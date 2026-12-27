package auth

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/base64"
	"errors"
	"fmt"
	"strings"
	"unicode/utf8"

	"golang.org/x/crypto/argon2"
)

const (
	// MinPassword and MaxPassword bound a password in characters.
	MinPassword = 12
	MaxPassword = 128

	saltLen = 16
	keyLen  = 32
	// maxHashing bounds concurrent hashes: each one holds Cost.MemoryKiB while it runs.
	maxHashing = 2
)

// ErrPasswordLength is returned for a new password outside MinPassword and MaxPassword.
var ErrPasswordLength = errors.New("auth: password length")

// Cost is the Argon2id work factor. It is stored with every hash, so it can be raised later.
type Cost struct {
	MemoryKiB uint32
	Passes    uint32
}

// DefaultCost is 64 MiB and three passes (RFC 9106, second recommended option, with one lane).
var DefaultCost = Cost{MemoryKiB: 64 << 10, Passes: 3}

// Passwords hashes and checks passwords with Argon2id.
type Passwords struct {
	cost  Cost
	slots chan struct{}
	dummy string // compared when an email is unknown, so the answer takes as long as for a known one
}

// NewPasswords returns a hasher. A zero cost means DefaultCost.
func NewPasswords(cost Cost) *Passwords {
	if cost == (Cost{}) {
		cost = DefaultCost
	}
	p := &Passwords{cost: cost, slots: make(chan struct{}, maxHashing)}
	p.dummy = p.encode(rand.Text())
	return p
}

// acquire takes a hashing slot. The caller must run the returned function.
func (p *Passwords) acquire(ctx context.Context) (func(), error) {
	select {
	case p.slots <- struct{}{}:
		return func() { <-p.slots }, nil
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

func checkLength(password string) error {
	if n := utf8.RuneCountInString(password); n < MinPassword || n > MaxPassword {
		return ErrPasswordLength
	}
	return nil
}

// Hash checks the length of a new password and returns its hash.
func (p *Passwords) Hash(ctx context.Context, password string) (string, error) {
	if err := checkLength(password); err != nil {
		return "", err
	}
	release, err := p.acquire(ctx)
	if err != nil {
		return "", err
	}
	defer release()
	return p.encode(password), nil
}

func (p *Passwords) encode(password string) string {
	salt := make([]byte, saltLen)
	_, _ = rand.Read(salt) // never fails: crypto/rand aborts the program instead
	key := argon2.IDKey([]byte(password), salt, p.cost.Passes, p.cost.MemoryKiB, 1, keyLen)
	b64 := base64.RawStdEncoding.EncodeToString
	return fmt.Sprintf("$argon2id$v=%d$m=%d,t=%d,p=1$%s$%s", argon2.Version, p.cost.MemoryKiB, p.cost.Passes, b64(salt), b64(key))
}

// matches compares a password with a stored hash. The caller holds a slot.
func matches(hash, password string) bool {
	parts := strings.Split(hash, "$")
	if len(parts) != 6 || parts[1] != "argon2id" {
		return false
	}
	var version int
	var c Cost
	var lanes uint8
	if _, err := fmt.Sscanf(parts[2], "v=%d", &version); err != nil || version != argon2.Version {
		return false
	}
	if _, err := fmt.Sscanf(parts[3], "m=%d,t=%d,p=%d", &c.MemoryKiB, &c.Passes, &lanes); err != nil || c.Passes == 0 || lanes == 0 {
		return false
	}
	salt, serr := base64.RawStdEncoding.DecodeString(parts[4])
	want, kerr := base64.RawStdEncoding.DecodeString(parts[5])
	if serr != nil || kerr != nil || len(want) != keyLen {
		return false
	}
	got := argon2.IDKey([]byte(password), salt, c.Passes, c.MemoryKiB, lanes, keyLen)
	return subtle.ConstantTimeCompare(got, want) == 1
}
