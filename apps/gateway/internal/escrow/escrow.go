// Package escrow seals integration secrets to the owner's X25519 escrow public key with HPKE
// (RFC 9180: DHKEM(X25519, HKDF-SHA256), HKDF-SHA256, AES-256-GCM), ADR-0005.
//
// The browser stores the sealed blobs inside the vault bundle but can never open them; only after a
// restore does it hand the escrow private key (kept inside the vault) to the gateway, which opens the
// blobs in memory and re-wraps the secrets under its own KEK.
package escrow

import (
	"crypto/ecdh"
	"crypto/hpke"
	"encoding/base64"
	"errors"
	"fmt"
)

// ErrOpen is returned for any failure to open a blob (wrong key, wrong context, tampering).
var ErrOpen = errors.New("escrow: cannot open blob")

// Info binds a blob to the integration it belongs to, so blobs cannot be swapped between records.
func Info(integrationID, provider string) []byte {
	return []byte("nyxholm/v1/escrow|" + integrationID + "|" + provider)
}

// ParsePublicKey decodes a base64url X25519 public key (32 bytes).
func ParsePublicKey(b64 string) ([]byte, error) {
	raw, err := base64.RawURLEncoding.DecodeString(b64)
	if err != nil || len(raw) != 32 {
		return nil, errors.New("escrow: public key must be 32 bytes, base64url")
	}
	if _, err := ecdh.X25519().NewPublicKey(raw); err != nil {
		return nil, errors.New("escrow: invalid X25519 public key")
	}
	return raw, nil
}

// Seal returns enc || ciphertext for plaintext, addressed to pub (raw 32-byte X25519 key).
func Seal(pub []byte, info, plaintext []byte) ([]byte, error) {
	pk, err := ecdh.X25519().NewPublicKey(pub)
	if err != nil {
		return nil, fmt.Errorf("escrow: public key: %w", err)
	}
	hp, err := hpke.NewDHKEMPublicKey(pk)
	if err != nil {
		return nil, err
	}
	return hpke.Seal(hp, hpke.HKDFSHA256(), hpke.AES256GCM(), info, plaintext)
}

// Open reverses Seal using the raw 32-byte X25519 private key.
func Open(priv []byte, info, blob []byte) ([]byte, error) {
	sk, err := ecdh.X25519().NewPrivateKey(priv)
	if err != nil {
		return nil, ErrOpen
	}
	hs, err := hpke.NewDHKEMPrivateKey(sk)
	if err != nil {
		return nil, ErrOpen
	}
	pt, err := hpke.Open(hs, hpke.HKDFSHA256(), hpke.AES256GCM(), info, blob)
	if err != nil {
		return nil, ErrOpen
	}
	return pt, nil
}

// ParsePrivateKey decodes a base64url X25519 private key (32 bytes).
func ParsePrivateKey(b64 string) ([]byte, error) {
	raw, err := base64.RawURLEncoding.DecodeString(b64)
	if err != nil || len(raw) != 32 {
		return nil, errors.New("escrow: private key must be 32 bytes, base64url")
	}
	return raw, nil
}
