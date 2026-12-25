// Package crypto implements the gateway's envelope encryption (blueprint §3.3, §10.2 A04):
// a server KEK (from a Docker secret) wraps a random per-token DEK; the DEK encrypts the token.
// Only standard primitives are used (AES-256-GCM, crypto/rand).
package crypto

import (
	"crypto/aes"
	"crypto/cipher"
	"crypto/rand"
	"errors"
	"fmt"
)

const (
	keySize     = 32
	nonceSize   = 12
	envelopeV1  = 1
	minEnvelope = 1 + nonceSize + keySize + 16 + nonceSize + 16
)

// ErrDecrypt is returned for any authentication or format failure. It carries no detail by design.
var ErrDecrypt = errors.New("crypto: decryption failed")

// Envelope seals and opens secrets under a KEK.
type Envelope struct{ kek cipher.AEAD }

// NewEnvelope returns an Envelope using the 32-byte kek.
func NewEnvelope(kek []byte) (*Envelope, error) {
	if len(kek) != keySize {
		return nil, fmt.Errorf("crypto: KEK must be %d bytes", keySize)
	}
	a, err := newGCM(kek)
	if err != nil {
		return nil, err
	}
	return &Envelope{kek: a}, nil
}

func newGCM(key []byte) (cipher.AEAD, error) {
	b, err := aes.NewCipher(key)
	if err != nil {
		return nil, err
	}
	return cipher.NewGCM(b)
}

// Seal encrypts plaintext. aad binds the ciphertext to its context (e.g. integration id) so blobs
// cannot be swapped between records. Layout: v(1) | nonceK(12) | wrappedDEK(32+16) | nonceD(12) | ct.
func (e *Envelope) Seal(plaintext, aad []byte) ([]byte, error) {
	dek := make([]byte, keySize)
	if _, err := rand.Read(dek); err != nil {
		return nil, err
	}
	defer zero(dek)
	data, err := newGCM(dek)
	if err != nil {
		return nil, err
	}
	nonceK, nonceD := make([]byte, nonceSize), make([]byte, nonceSize)
	if _, err := rand.Read(nonceK); err != nil {
		return nil, err
	}
	if _, err := rand.Read(nonceD); err != nil {
		return nil, err
	}
	out := make([]byte, 0, minEnvelope+len(plaintext))
	out = append(out, envelopeV1)
	out = append(out, nonceK...)
	out = e.kek.Seal(out, nonceK, dek, aad)
	out = append(out, nonceD...)
	out = data.Seal(out, nonceD, plaintext, aad)
	return out, nil
}

// Open decrypts a blob produced by Seal with the same aad.
func (e *Envelope) Open(blob, aad []byte) ([]byte, error) {
	if len(blob) < minEnvelope || blob[0] != envelopeV1 {
		return nil, ErrDecrypt
	}
	nonceK := blob[1 : 1+nonceSize]
	wrapped := blob[1+nonceSize : 1+nonceSize+keySize+16]
	rest := blob[1+nonceSize+keySize+16:]
	dek, err := e.kek.Open(nil, nonceK, wrapped, aad)
	if err != nil {
		return nil, ErrDecrypt
	}
	defer zero(dek)
	data, err := newGCM(dek)
	if err != nil {
		return nil, ErrDecrypt
	}
	pt, err := data.Open(nil, rest[:nonceSize], rest[nonceSize:], aad)
	if err != nil {
		return nil, ErrDecrypt
	}
	return pt, nil
}

// Rewrap re-wraps blob's DEK under newKEK without touching the ciphertext (KEK rotation).
func (e *Envelope) Rewrap(blob, aad []byte, next *Envelope) ([]byte, error) {
	if len(blob) < minEnvelope || blob[0] != envelopeV1 {
		return nil, ErrDecrypt
	}
	nonceK := blob[1 : 1+nonceSize]
	wrapped := blob[1+nonceSize : 1+nonceSize+keySize+16]
	dek, err := e.kek.Open(nil, nonceK, wrapped, aad)
	if err != nil {
		return nil, ErrDecrypt
	}
	defer zero(dek)
	newNonce := make([]byte, nonceSize)
	if _, err := rand.Read(newNonce); err != nil {
		return nil, err
	}
	out := make([]byte, 0, len(blob))
	out = append(out, envelopeV1)
	out = append(out, newNonce...)
	out = next.kek.Seal(out, newNonce, dek, aad)
	out = append(out, blob[1+nonceSize+keySize+16:]...)
	return out, nil
}

func zero(b []byte) {
	for i := range b {
		b[i] = 0
	}
}

// Zero overwrites b (best effort in Go; blueprint §10.3).
func Zero(b []byte) { zero(b) }
