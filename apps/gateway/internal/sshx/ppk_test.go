package sshx

import (
	"bytes"
	"crypto/aes"
	"crypto/cipher"
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/hmac"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha1" // #nosec G505 -- test builder for the legacy PPK v2 format
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"errors"
	"fmt"
	"math/big"
	"strings"
	"testing"

	"golang.org/x/crypto/argon2"
	"golang.org/x/crypto/ssh"
)

func wstr(b []byte) []byte { return append(binary.BigEndian.AppendUint32(nil, uint32(len(b))), b...) }
func wmp(n *big.Int) []byte {
	b := n.Bytes()
	if len(b) > 0 && b[0]&0x80 != 0 {
		b = append([]byte{0}, b...)
	}
	return wstr(b)
}

func lines(b []byte) (int, string) {
	e := base64.StdEncoding.EncodeToString(b)
	var out []string
	for len(e) > 64 {
		out = append(out, e[:64])
		e = e[64:]
	}
	out = append(out, e)
	return len(out), strings.Join(out, "\n")
}

// buildPPK writes a PuTTY key file for tests (v2 or v3, optionally encrypted).
func buildPPK(t *testing.T, version int, raw any, pass string) (string, ssh.PublicKey) {
	t.Helper()
	var algo string
	var pub, priv []byte
	switch k := raw.(type) {
	case *rsa.PrivateKey:
		algo = "ssh-rsa"
		pub = append(append(wstr([]byte(algo)), wmp(big.NewInt(int64(k.E)))...), wmp(k.N)...)
		priv = append(append(append(wmp(k.D), wmp(k.Primes[0])...), wmp(k.Primes[1])...), wmp(k.Precomputed.Qinv)...)
	case ed25519.PrivateKey:
		algo = "ssh-ed25519"
		pub = append(wstr([]byte(algo)), wstr(k.Public().(ed25519.PublicKey))...)
		priv = wmp(new(big.Int).SetBytes(k.Seed()))
	case *ecdsa.PrivateKey:
		algo = "ecdsa-sha2-nistp256"
		pt, _ := k.PublicKey.Bytes()
		pub = append(append(wstr([]byte(algo)), wstr([]byte("nistp256"))...), wstr(pt)...)
		db, _ := k.Bytes()
		priv = wmp(new(big.Int).SetBytes(db))
	}
	sp, _ := ssh.NewPublicKey(publicOf(raw))
	enc := "none"
	if pass != "" {
		enc = "aes256-cbc"
	}
	pad := func(b []byte) []byte {
		if pass == "" {
			return b
		}
		for len(b)%16 != 0 {
			b = append(b, 'x')
		}
		return b
	}
	priv = pad(priv)
	comment := "test-key"
	var macKey, ct []byte
	kdfLines := ""
	ct = priv
	switch version {
	case 2:
		if pass != "" {
			key := make([]byte, 40)
			for i := 0; i < 2; i++ {
				h := sha1.New()
				h.Write([]byte{0, 0, 0, byte(i)})
				h.Write([]byte(pass))
				copy(key[i*20:], h.Sum(nil))
			}
			b, _ := aes.NewCipher(key[:32])
			ct = make([]byte, len(priv))
			cipher.NewCBCEncrypter(b, make([]byte, 16)).CryptBlocks(ct, priv)
		}
		h := sha1.New()
		h.Write([]byte("putty-private-key-file-mac-key"))
		h.Write([]byte(pass))
		macKey = h.Sum(nil)
	case 3:
		macKey = nil
		if pass != "" {
			salt := bytes.Repeat([]byte{7}, 16)
			d := argon2.IDKey([]byte(pass), salt, 2, 64, 1, 80)
			b, _ := aes.NewCipher(d[:32])
			ct = make([]byte, len(priv))
			cipher.NewCBCEncrypter(b, d[32:48]).CryptBlocks(ct, priv)
			macKey = d[48:80]
			kdfLines = fmt.Sprintf("Key-Derivation: Argon2id\nArgon2-Memory: 64\nArgon2-Passes: 2\nArgon2-Parallelism: 1\nArgon2-Salt: %x\n", salt)
		}
	}
	var mb []byte
	for _, s := range [][]byte{[]byte(algo), []byte(enc), []byte(comment), pub, priv} {
		mb = append(mb, wstr(s)...)
	}
	var sum []byte
	if version == 2 {
		m := hmac.New(sha1.New, macKey)
		m.Write(mb)
		sum = m.Sum(nil)
	} else {
		m := hmac.New(sha256.New, macKey)
		m.Write(mb)
		sum = m.Sum(nil)
	}
	pn, pl := lines(pub)
	cn, cl := lines(ct)
	return fmt.Sprintf("PuTTY-User-Key-File-%d: %s\nEncryption: %s\nComment: %s\nPublic-Lines: %d\n%s\n%sPrivate-Lines: %d\n%s\nPrivate-MAC: %x\n", version, algo, enc, comment, pn, pl, kdfLines, cn, cl, sum), sp
}

func publicOf(raw any) any {
	switch k := raw.(type) {
	case *rsa.PrivateKey:
		return &k.PublicKey
	case ed25519.PrivateKey:
		return k.Public()
	case *ecdsa.PrivateKey:
		return &k.PublicKey
	}
	return nil
}

func TestConvertPPKAllTypesVersionsAndPassphrases(t *testing.T) {
	rk, _ := rsa.GenerateKey(rand.Reader, 2048)
	_, ek, _ := ed25519.GenerateKey(rand.Reader)
	ck, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	for name, raw := range map[string]any{"rsa": rk, "ed25519": ek, "ecdsa": ck} {
		for _, v := range []int{2, 3} {
			for _, pass := range []string{"", "s3cret pass"} {
				text, want := buildPPK(t, v, raw, pass)
				if !IsPPK(text) {
					t.Fatal("IsPPK")
				}
				pemText, err := ConvertPPK(text, pass)
				if err != nil {
					t.Fatalf("%s v%d pass=%q: %v", name, v, pass, err)
				}
				got, err := InspectKey(pemText, "")
				if err != nil || got.Fingerprint != ssh.FingerprintSHA256(want) {
					t.Fatalf("%s v%d: fingerprint mismatch: %v", name, v, err)
				}
				if pass != "" {
					if _, err := ConvertPPK(text, "wrong"); !errors.Is(err, ErrPPKPassphrase) {
						t.Fatalf("%s v%d: wrong passphrase must be rejected: %v", name, v, err)
					}
				}
			}
		}
	}
}

func TestConvertPPKRejectsDamagedFiles(t *testing.T) {
	_, ek, _ := ed25519.GenerateKey(rand.Reader)
	text, _ := buildPPK(t, 3, ek, "")
	if _, err := ConvertPPK(strings.Replace(text, "Comment: test-key", "Comment: other", 1), ""); err == nil {
		t.Fatal("a tampered comment must fail the MAC")
	}
	for _, bad := range []string{"", "PuTTY-User-Key-File-3: ssh-rsa\n", "PuTTY-User-Key-File-9: ssh-rsa\nEncryption: none\n", "garbage"} {
		if _, err := ConvertPPK(bad, ""); err == nil {
			t.Fatalf("must reject %q", bad)
		}
	}
	if IsPPK("-----BEGIN OPENSSH PRIVATE KEY-----") {
		t.Fatal("not a ppk")
	}
}
