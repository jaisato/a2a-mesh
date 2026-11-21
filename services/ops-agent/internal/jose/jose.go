// Package jose holds the EC P-256 key handling the agent shares between its card signature and the
// approval tokens it verifies: PKCS#8 PEM loading, RFC 7638 thumbprints and pinned JWKS files.
package jose

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"os"
)

var b64 = base64.RawURLEncoding.Strict()

// JWK is the public JWK of an ES256 key, with kid = its RFC 7638 thumbprint.
type JWK struct {
	Kty string `json:"kty"`
	Use string `json:"use,omitempty"`
	Crv string `json:"crv"`
	Kid string `json:"kid"`
	X   string `json:"x"`
	Y   string `json:"y"`
	Alg string `json:"alg,omitempty"`
	// TestOnly marks a throwaway key (`make keys` writes it for the test approver): the agent refuses
	// a JWKS holding one unless MESH_ENV is local or test.
	TestOnly bool `json:"mesh_test_only,omitempty"`
}

// JWKS is a JSON Web Key Set.
type JWKS struct {
	Keys []JWK `json:"keys"`
}

// PublicJWK describes pub as a signing JWK.
func PublicJWK(pub *ecdsa.PublicKey) JWK {
	x, y := coordinates(pub)
	return JWK{Kty: "EC", Use: "sig", Crv: "P-256", Kid: Thumbprint(pub), X: x, Y: y, Alg: "ES256"}
}

// Thumbprint is the RFC 7638 JWK thumbprint of pub: SHA-256 over its required members in
// lexicographic order, base64url without padding.
func Thumbprint(pub *ecdsa.PublicKey) string {
	x, y := coordinates(pub)
	sum := sha256.Sum256([]byte(`{"crv":"P-256","kty":"EC","x":"` + x + `","y":"` + y + `"}`))
	return b64.EncodeToString(sum[:])
}

func coordinates(pub *ecdsa.PublicKey) (string, string) {
	point, _ := pub.Bytes() // 0x04 || X || Y; cannot fail for a P-256 key
	return b64.EncodeToString(point[1:33]), b64.EncodeToString(point[33:])
}

// LoadPrivateKey reads an EC P-256 private key in PKCS#8 PEM, as `make keys` writes it.
func LoadPrivateKey(path string) (*ecdsa.PrivateKey, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("signing key: %w", err)
	}
	block, _ := pem.Decode(data)
	if block == nil || block.Type != "PRIVATE KEY" {
		return nil, errors.New("signing key: not a PKCS#8 PEM private key")
	}
	key, err := x509.ParsePKCS8PrivateKey(block.Bytes)
	if err != nil {
		return nil, errors.New("signing key: unreadable PKCS#8")
	}
	ec, ok := key.(*ecdsa.PrivateKey)
	if !ok || ec.Curve != elliptic.P256() {
		return nil, errors.New("signing key: not an EC P-256 key")
	}
	return ec, nil
}

// TestOnly reports whether a JWKS document marks any key test-only. Unreadable documents are
// ParseJWKS's business; they never reach this check.
func TestOnly(data []byte) bool {
	var set JWKS
	_ = json.Unmarshal(data, &set)
	for _, key := range set.Keys {
		if key.TestOnly {
			return true
		}
	}
	return false
}

// ParseJWKS reads a pinned JWKS of ES256 keys. Every key must be EC P-256 on the curve, and its kid
// must be its own thumbprint, so a kid can never name another key.
func ParseJWKS(data []byte) (map[string]*ecdsa.PublicKey, error) {
	var set JWKS
	if err := json.Unmarshal(data, &set); err != nil {
		return nil, errors.New("jwks: not a JWKS document")
	}
	keys := make(map[string]*ecdsa.PublicKey, len(set.Keys))
	for i, key := range set.Keys {
		if key.Kty != "EC" || key.Crv != "P-256" || (key.Alg != "" && key.Alg != "ES256") || (key.Use != "" && key.Use != "sig") {
			return nil, fmt.Errorf("jwks: key %d is not an ES256 signing key", i)
		}
		x, errX := b64.DecodeString(key.X)
		y, errY := b64.DecodeString(key.Y)
		if errX != nil || errY != nil || len(x) != 32 || len(y) != 32 {
			return nil, fmt.Errorf("jwks: key %d has malformed coordinates", i)
		}
		pub, err := ecdsa.ParseUncompressedPublicKey(elliptic.P256(), append(append([]byte{4}, x...), y...))
		if err != nil {
			return nil, fmt.Errorf("jwks: key %d is not on P-256", i)
		}
		if key.Kid != Thumbprint(pub) {
			return nil, fmt.Errorf("jwks: key %d: kid is not its RFC 7638 thumbprint", i)
		}
		if _, seen := keys[key.Kid]; seen {
			return nil, fmt.Errorf("jwks: key %d repeats a kid", i)
		}
		keys[key.Kid] = pub
	}
	if len(keys) == 0 {
		return nil, errors.New("jwks: no keys")
	}
	return keys, nil
}
