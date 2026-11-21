// Package approvaltest mints approval tokens with throwaway keys for tests. It is never imported by
// production code; the agent only verifies.
package approvaltest

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"testing"
	"time"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/jose"
)

// Key is a throwaway approver key and its RFC 7638 kid.
type Key struct {
	Private *ecdsa.PrivateKey
	Kid     string
}

// NewKey generates an EC P-256 approver key.
func NewKey(t testing.TB) *Key {
	t.Helper()
	private, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	return &Key{Private: private, Kid: jose.Thumbprint(&private.PublicKey)}
}

// JWKS is the key's public JWKS, as MESH_APPROVAL_JWKS_FILE holds it.
func (k *Key) JWKS(t testing.TB) []byte {
	t.Helper()
	data, err := json.Marshal(jose.JWKS{Keys: []jose.JWK{jose.PublicJWK(&k.Private.PublicKey)}})
	if err != nil {
		t.Fatal(err)
	}
	return data
}

// Header is the protected header the console signs with.
func Header(kid string) map[string]any {
	return map[string]any{"alg": "ES256", "typ": "JWT", "kid": kid}
}

// Claims are valid approval-claims.v1 for open_ticket, issued a minute before now for 15 minutes.
func Claims(now time.Time, audience, actionID, incidentID, payloadSHA256 string) map[string]any {
	return map[string]any{
		"iss": "https://mesh.jasato.com/console", "sub": "approver-test",
		"aud": []string{audience}, "iat": now.Add(-time.Minute).Unix(), "exp": now.Add(14 * time.Minute).Unix(),
		"jti": "7c2e9b14-4a6f-4d0b-b3e8-5f1a2c9d8e47", "roles": []string{"incident-approver"},
		"act": map[string]any{
			"incident_id": incidentID, "action_id": actionID, "skill": "open_ticket", "payload_sha256": payloadSHA256,
		},
	}
}

// Sign returns the compact JWS of claims under header, signed with ES256.
func (k *Key) Sign(t testing.TB, header, claims map[string]any) string {
	t.Helper()
	payload, err := json.Marshal(claims)
	if err != nil {
		t.Fatal(err)
	}
	return k.SignRaw(t, header, payload)
}

// SignRaw signs payload bytes as they are, for tokens whose claims are not even JSON.
func (k *Key) SignRaw(t testing.TB, header map[string]any, payload []byte) string {
	t.Helper()
	rawHeader, err := json.Marshal(header)
	if err != nil {
		t.Fatal(err)
	}
	input := encode(rawHeader) + "." + encode(payload)
	digest := sha256.Sum256([]byte(input))
	r, s, err := ecdsa.Sign(rand.Reader, k.Private, digest[:])
	if err != nil {
		t.Fatal(err)
	}
	return input + "." + encode(append(r.FillBytes(make([]byte, 32)), s.FillBytes(make([]byte, 32))...))
}

func encode(data []byte) string { return base64.RawURLEncoding.EncodeToString(data) }
