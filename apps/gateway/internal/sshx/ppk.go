package sshx

import (
	"bytes"
	"crypto/aes"
	"crypto/cipher"
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/hmac"
	"crypto/rsa"
	"crypto/sha1" // #nosec G505 -- PuTTY PPK v2 defines SHA-1 for its key derivation and MAC; reading legacy files only
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"errors"
	"math/big"
	"strconv"
	"strings"

	"golang.org/x/crypto/argon2"
)

// ErrPPKPassphrase means the .ppk is encrypted and the passphrase is missing or wrong.
var ErrPPKPassphrase = errors.New("sshx: ppk passphrase required or wrong")

// IsPPK reports whether text looks like a PuTTY private key file.
func IsPPK(text string) bool {
	return strings.HasPrefix(strings.TrimSpace(text), "PuTTY-User-Key-File-")
}

type ppkFile struct {
	version             int
	algo, enc, comment  string
	pub, priv           []byte
	kdf                 string
	memory, passes, par uint32
	salt                []byte
	mac                 string
}

func parsePPKFile(text string) (*ppkFile, error) {
	lines := strings.Split(strings.ReplaceAll(text, "\r\n", "\n"), "\n")
	f := &ppkFile{}
	i := 0
	next := func() (string, string, bool) {
		for i < len(lines) {
			l := lines[i]
			i++
			if strings.TrimSpace(l) == "" {
				continue
			}
			k, v, ok := strings.Cut(l, ": ")
			if !ok {
				k, v, ok = strings.Cut(l, ":")
			}
			return strings.TrimSpace(k), strings.TrimSpace(v), ok
		}
		return "", "", false
	}
	blob := func(n string) ([]byte, error) {
		c, err := strconv.Atoi(n)
		if err != nil || c < 1 || c > 512 || i+c > len(lines) {
			return nil, ErrBadKey
		}
		var sb strings.Builder
		for j := 0; j < c; j++ {
			sb.WriteString(strings.TrimSpace(lines[i]))
			i++
		}
		return base64.StdEncoding.DecodeString(sb.String())
	}
	for {
		k, v, ok := next()
		if !ok {
			break
		}
		var err error
		switch {
		case strings.HasPrefix(k, "PuTTY-User-Key-File-"):
			f.version, _ = strconv.Atoi(strings.TrimPrefix(k, "PuTTY-User-Key-File-"))
			f.algo = v
		case k == "Encryption":
			f.enc = v
		case k == "Comment":
			f.comment = v
		case k == "Public-Lines":
			f.pub, err = blob(v)
		case k == "Private-Lines":
			f.priv, err = blob(v)
		case k == "Key-Derivation":
			f.kdf = v
		case k == "Argon2-Memory":
			n, _ := strconv.ParseUint(v, 10, 32)
			f.memory = uint32(n)
		case k == "Argon2-Passes":
			n, _ := strconv.ParseUint(v, 10, 32)
			f.passes = uint32(n)
		case k == "Argon2-Parallelism":
			n, _ := strconv.ParseUint(v, 10, 32)
			f.par = uint32(n)
		case k == "Argon2-Salt":
			f.salt = unhex(v)
		case k == "Private-MAC":
			f.mac = strings.ToLower(v)
		}
		if err != nil {
			return nil, ErrBadKey
		}
	}
	if (f.version != 2 && f.version != 3) || f.algo == "" || len(f.pub) == 0 || len(f.priv) == 0 || (f.enc != "none" && f.enc != "aes256-cbc") {
		return nil, ErrBadKey
	}
	return f, nil
}

func unhex(s string) []byte {
	b := make([]byte, 0, len(s)/2)
	for i := 0; i+1 < len(s); i += 2 {
		v, err := strconv.ParseUint(s[i:i+2], 16, 8)
		if err != nil {
			return nil
		}
		b = append(b, byte(v))
	}
	return b
}

// sshReader reads SSH wire-format strings and mpints.
type sshReader struct{ b []byte }

func (r *sshReader) str() ([]byte, error) {
	if len(r.b) < 4 {
		return nil, ErrBadKey
	}
	n := binary.BigEndian.Uint32(r.b)
	if int64(n) > int64(len(r.b)-4) { // both fit in int64; no overflow
		return nil, ErrBadKey
	}
	out := r.b[4 : 4+n]
	r.b = r.b[4+n:]
	return out, nil
}
func (r *sshReader) mp() (*big.Int, error) {
	b, err := r.str()
	if err != nil {
		return nil, err
	}
	return new(big.Int).SetBytes(b), nil
}

// ConvertPPK turns a PuTTY .ppk (v2 or v3, optionally encrypted) into an unencrypted OpenSSH private key PEM. The MAC is verified,
// so a wrong passphrase or a damaged file is rejected (SSH-11).
func ConvertPPK(text, passphrase string) (string, error) {
	f, err := parsePPKFile(text)
	if err != nil {
		return "", err
	}
	priv := f.priv
	var macKey []byte
	switch f.version {
	case 2:
		if f.enc == "aes256-cbc" {
			key := make([]byte, 32)
			for i, c := range []byte{0, 1} {
				h := sha1.New() // #nosec G401
				h.Write([]byte{0, 0, 0, c})
				h.Write([]byte(passphrase))
				copy(key[i*20:], h.Sum(nil))
			}
			priv, err = cbcDecrypt(key[:32], make([]byte, 16), priv)
			if err != nil {
				return "", err
			}
		}
		h := sha1.New() // #nosec G401
		h.Write([]byte("putty-private-key-file-mac-key"))
		if f.enc == "aes256-cbc" {
			h.Write([]byte(passphrase))
		}
		macKey = h.Sum(nil)
	case 3:
		macKey = nil
		if f.enc == "aes256-cbc" {
			if len(f.salt) == 0 || f.memory == 0 || f.passes == 0 || f.par == 0 || f.par > 255 || f.memory > 1<<20 || f.passes > 64 {
				return "", ErrBadKey
			}
			var typ func([]byte, []byte, uint32, uint32, uint8, uint32) []byte
			switch strings.ToLower(f.kdf) {
			case "argon2id":
				typ = argon2.IDKey
			case "argon2i":
				typ = argon2.Key
			default:
				return "", ErrBadKey
			}
			d := typ([]byte(passphrase), f.salt, f.passes, f.memory, uint8(f.par&0xff), 80)
			priv, err = cbcDecrypt(d[:32], d[32:48], priv)
			if err != nil {
				return "", err
			}
			macKey = d[48:80]
		}
	}
	// MAC over: string(algo) string(enc) string(comment) string(pub) string(priv-decrypted).
	var mb []byte
	for _, s := range [][]byte{[]byte(f.algo), []byte(f.enc), []byte(f.comment), f.pub, priv} {
		mb = binary.BigEndian.AppendUint32(mb, uint32(len(s)&0x7fffffff)) // lengths are bounded by the file size
		mb = append(mb, s...)
	}
	var sum []byte
	if f.version == 2 {
		m := hmac.New(sha1.New, macKey) // #nosec G401
		m.Write(mb)
		sum = m.Sum(nil)
	} else {
		m := hmac.New(sha256.New, macKey)
		m.Write(mb)
		sum = m.Sum(nil)
	}
	if !hmac.Equal([]byte(f.mac), []byte(hexs(sum))) {
		if f.enc != "none" {
			return "", ErrPPKPassphrase
		}
		return "", ErrBadKey
	}
	raw, err := ppkPrivateKey(f.algo, f.pub, priv)
	if err != nil {
		return "", err
	}
	return marshalOpenSSH(raw, f.comment)
}

func hexs(b []byte) string {
	const d = "0123456789abcdef"
	out := make([]byte, 0, len(b)*2)
	for _, c := range b {
		out = append(out, d[c>>4], d[c&15])
	}
	return string(out)
}

func cbcDecrypt(key, iv, data []byte) ([]byte, error) {
	if len(data)%aes.BlockSize != 0 || len(data) == 0 {
		return nil, ErrBadKey
	}
	b, err := aes.NewCipher(key)
	if err != nil {
		return nil, ErrBadKey
	}
	out := make([]byte, len(data))
	cipher.NewCBCDecrypter(b, iv).CryptBlocks(out, data) // #nosec G407 -- fixed IV is part of the PPK format
	return out, nil
}

func ppkPrivateKey(algo string, pubBlob, priv []byte) (any, error) {
	pr := &sshReader{b: pubBlob}
	if _, err := pr.str(); err != nil { // algorithm name
		return nil, err
	}
	sr := &sshReader{b: priv}
	switch algo {
	case "ssh-rsa":
		e, err := pr.mp()
		if err != nil {
			return nil, err
		}
		n, err := pr.mp()
		if err != nil {
			return nil, err
		}
		d, err := sr.mp()
		if err != nil {
			return nil, err
		}
		p, err := sr.mp()
		if err != nil {
			return nil, err
		}
		q, err := sr.mp()
		if err != nil {
			return nil, err
		}
		k := &rsa.PrivateKey{PublicKey: rsa.PublicKey{N: n, E: int(e.Int64())}, D: d, Primes: []*big.Int{p, q}}
		if k.Validate() != nil {
			return nil, ErrBadKey
		}
		k.Precompute()
		return k, nil
	case "ssh-ed25519":
		seed, err := sr.str()
		if err != nil {
			return nil, err
		}
		seed = bytes.TrimLeft(seed, "\x00")
		if len(seed) > 32 || len(seed) == 0 {
			return nil, ErrBadKey
		}
		s := make([]byte, 32)
		copy(s[32-len(seed):], seed)
		return ed25519.NewKeyFromSeed(s), nil
	case "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521":
		var c elliptic.Curve
		switch algo {
		case "ecdsa-sha2-nistp256":
			c = elliptic.P256()
		case "ecdsa-sha2-nistp384":
			c = elliptic.P384()
		default:
			c = elliptic.P521()
		}
		d, err := sr.mp()
		if err != nil {
			return nil, err
		}
		sz := (c.Params().BitSize + 7) / 8
		raw := d.Bytes()
		if len(raw) > sz {
			return nil, ErrBadKey
		}
		padded := make([]byte, sz)
		copy(padded[sz-len(raw):], raw)
		k, err := ecdsa.ParseRawPrivateKey(c, padded) // validates the scalar and derives the public point
		if err != nil {
			return nil, ErrBadKey
		}
		return k, nil
	}
	return nil, ErrBadKey
}
