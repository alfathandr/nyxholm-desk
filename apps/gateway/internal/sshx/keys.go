package sshx

import (
	"crypto/ed25519"
	"crypto/rand"
	"crypto/rsa"
	"encoding/pem"
	"errors"
	"strings"

	"golang.org/x/crypto/ssh"
)

// KeyInfo describes a key pair.
type KeyInfo struct {
	Type            string // ssh-ed25519, ssh-rsa, ecdsa-sha2-nistp256, ...
	PublicKey       string // authorized_keys line (without comment)
	Fingerprint     string // SHA256:...
	NeedsPassphrase bool
}

// ErrBadKey is returned for unreadable or unsupported key material.
var ErrBadKey = errors.New("sshx: invalid key")

// GenerateKey creates an Ed25519 (default) or RSA 4096 key pair (SSH-12). The private key is returned in OpenSSH
// format, encrypted when a passphrase is given. Nothing is stored by the gateway.
func GenerateKey(kind, passphrase, comment string) (privatePEM string, info KeyInfo, err error) {
	var raw any
	switch kind {
	case "", "ed25519":
		_, sk, gerr := ed25519.GenerateKey(rand.Reader)
		if gerr != nil {
			return "", KeyInfo{}, gerr
		}
		raw = sk
	case "rsa4096":
		k, gerr := rsa.GenerateKey(rand.Reader, 4096)
		if gerr != nil {
			return "", KeyInfo{}, gerr
		}
		raw = k
	default:
		return "", KeyInfo{}, ErrBadKey
	}
	var blk *pem.Block
	if passphrase == "" {
		blk, err = ssh.MarshalPrivateKey(raw, comment)
	} else {
		blk, err = ssh.MarshalPrivateKeyWithPassphrase(raw, comment, []byte(passphrase))
	}
	if err != nil {
		return "", KeyInfo{}, err
	}
	signer, err := ssh.NewSignerFromKey(raw)
	if err != nil {
		return "", KeyInfo{}, err
	}
	return string(pem.EncodeToMemory(blk)), describe(signer.PublicKey()), nil
}

func describe(pub ssh.PublicKey) KeyInfo {
	return KeyInfo{
		Type:        pub.Type(),
		PublicKey:   strings.TrimSpace(string(ssh.MarshalAuthorizedKey(pub))),
		Fingerprint: ssh.FingerprintSHA256(pub),
	}
}

// InspectKey reads a private key (OpenSSH, PEM RSA/ECDSA, PKCS#8) and derives its public half and fingerprint
// (SSH-10/11/14). If the key is encrypted and no passphrase is given, NeedsPassphrase is set.
func InspectKey(privatePEM, passphrase string) (KeyInfo, error) {
	var signer ssh.Signer
	var err error
	if passphrase != "" {
		signer, err = ssh.ParsePrivateKeyWithPassphrase([]byte(privatePEM), []byte(passphrase))
	} else {
		signer, err = ssh.ParsePrivateKey([]byte(privatePEM))
	}
	var missing *ssh.PassphraseMissingError
	switch {
	case errors.As(err, &missing):
		return KeyInfo{NeedsPassphrase: true}, nil
	case err != nil:
		return KeyInfo{}, ErrBadKey
	}
	return describe(signer.PublicKey()), nil
}

// marshalOpenSSH serialises a private key as an unencrypted OpenSSH PEM.
func marshalOpenSSH(raw any, comment string) (string, error) {
	blk, err := ssh.MarshalPrivateKey(raw, comment)
	if err != nil {
		return "", ErrBadKey
	}
	return string(pem.EncodeToMemory(blk)), nil
}
