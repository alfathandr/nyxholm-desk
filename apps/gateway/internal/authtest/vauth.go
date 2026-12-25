// Package authtest provides a software FIDO2 authenticator for tests (ES256, "none" attestation, UV on).
package authtest

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"testing"

	"github.com/fxamacker/cbor/v2"
)

// Authenticator is a minimal software FIDO2 authenticator (ES256, "none" attestation, UV always on)
// so ceremonies can be tested end to end without a browser.
// credIDLen is the credential id size this authenticator generates.
const credIDLen = 32

type Authenticator struct {
	t       *testing.T
	RPID    string
	Origin  string
	CredID  []byte
	key     *ecdsa.PrivateKey
	Counter uint32
	Handle  []byte
	PRF     bool
}

func New(t *testing.T, rpID, origin string) *Authenticator {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	id := make([]byte, credIDLen)
	_, _ = rand.Read(id)
	return &Authenticator{t: t, RPID: rpID, Origin: origin, CredID: id, key: key, PRF: true}
}

func B64(b []byte) string { return base64.RawURLEncoding.EncodeToString(b) }

func (v *Authenticator) clientData(typ, challenge string) []byte {
	b, _ := json.Marshal(map[string]any{"type": typ, "challenge": challenge, "origin": v.Origin, "crossOrigin": false})
	return b
}

func ChallengeOf(t *testing.T, options any) (challenge string, raw []byte) {
	t.Helper()
	raw, err := json.Marshal(options)
	if err != nil {
		t.Fatal(err)
	}
	var o struct {
		PublicKey struct {
			Challenge string `json:"challenge"`
			User      struct {
				ID string `json:"id"`
			} `json:"user"`
		} `json:"publicKey"`
	}
	if err := json.Unmarshal(raw, &o); err != nil || o.PublicKey.Challenge == "" {
		t.Fatalf("no challenge in options: %s", raw)
	}
	return o.PublicKey.Challenge, raw
}

// Register answers a registration options object and returns the credential JSON.
func (v *Authenticator) Register(options any) []byte {
	v.t.Helper()
	challenge, raw := ChallengeOf(v.t, options)
	var o struct {
		PublicKey struct {
			User struct {
				ID string `json:"id"`
			} `json:"user"`
		} `json:"publicKey"`
	}
	_ = json.Unmarshal(raw, &o)
	v.Handle, _ = base64.RawURLEncoding.DecodeString(o.PublicKey.User.ID)

	pub, err := v.key.PublicKey.Bytes() // 0x04 || X || Y
	if err != nil {
		v.t.Fatal(err)
	}
	x, y := pub[1:33], pub[33:65]
	cose, err := cbor.Marshal(map[int]any{1: 2, 3: -7, -1: 1, -2: x, -3: y})
	if err != nil {
		v.t.Fatal(err)
	}
	rpHash := sha256.Sum256([]byte(v.RPID))
	var ad bytes.Buffer
	ad.Write(rpHash[:])
	ad.WriteByte(0x45) // UP | UV | AT
	_ = binary.Write(&ad, binary.BigEndian, v.Counter)
	ad.Write(make([]byte, 16)) // AAGUID
	_ = binary.Write(&ad, binary.BigEndian, uint16(credIDLen))
	ad.Write(v.CredID)
	ad.Write(cose)
	att, err := cbor.Marshal(map[string]any{"fmt": "none", "attStmt": map[string]any{}, "authData": ad.Bytes()})
	if err != nil {
		v.t.Fatal(err)
	}
	out, _ := json.Marshal(map[string]any{
		"id": B64(v.CredID), "rawId": B64(v.CredID), "type": "public-key",
		"response": map[string]any{
			"clientDataJSON":    B64(v.clientData("webauthn.create", challenge)),
			"attestationObject": B64(att),
			"transports":        []string{"internal"},
		},
		"clientExtensionResults": map[string]any{"prf": map[string]any{"enabled": v.PRF}},
	})
	return out
}

// Assert answers an assertion options object and returns the credential JSON.
func (v *Authenticator) Assert(options any) []byte { return v.AssertWith(options, v.Handle, 0x05) }

func (v *Authenticator) AssertWith(options any, userHandle []byte, flags byte) []byte {
	v.t.Helper()
	challenge, _ := ChallengeOf(v.t, options)
	v.Counter++
	rpHash := sha256.Sum256([]byte(v.RPID))
	var ad bytes.Buffer
	ad.Write(rpHash[:])
	ad.WriteByte(flags) // UP | UV
	_ = binary.Write(&ad, binary.BigEndian, v.Counter)
	cd := v.clientData("webauthn.get", challenge)
	cdHash := sha256.Sum256(cd)
	digest := sha256.Sum256(append(append([]byte{}, ad.Bytes()...), cdHash[:]...))
	sig, err := ecdsa.SignASN1(rand.Reader, v.key, digest[:])
	if err != nil {
		v.t.Fatal(err)
	}
	out, _ := json.Marshal(map[string]any{
		"id": B64(v.CredID), "rawId": B64(v.CredID), "type": "public-key",
		"response": map[string]any{
			"clientDataJSON": B64(cd), "authenticatorData": B64(ad.Bytes()), "signature": B64(sig), "userHandle": B64(userHandle),
		},
		"clientExtensionResults": map[string]any{},
	})
	return out
}
