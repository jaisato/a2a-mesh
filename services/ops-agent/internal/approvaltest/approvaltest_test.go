package approvaltest

import (
	"crypto/ecdsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"math/big"
	"strings"
	"testing"
	"time"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/jose"
)

func TestMintedTokensVerifyWithThePublishedKey(t *testing.T) {
	key := NewKey(t)
	token := key.Sign(t, Header(key.Kid), Claims(time.Unix(1795158600, 0), "ops-agent", "act-a", "inc-1", strings.Repeat("a", 64)))
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		t.Fatalf("token = %q", token)
	}
	var claims map[string]any
	payload, _ := base64.RawURLEncoding.DecodeString(parts[1])
	if err := json.Unmarshal(payload, &claims); err != nil || claims["exp"].(float64)-claims["iat"].(float64) != 900 {
		t.Fatalf("claims = %v, %v", claims, err)
	}
	keys, err := jose.ParseJWKS(key.JWKS(t))
	if err != nil {
		t.Fatal(err)
	}
	sig, _ := base64.RawURLEncoding.DecodeString(parts[2])
	digest := sha256.Sum256([]byte(parts[0] + "." + parts[1]))
	if !ecdsa.Verify(keys[key.Kid], digest[:], new(big.Int).SetBytes(sig[:32]), new(big.Int).SetBytes(sig[32:])) {
		t.Fatal("the signature does not verify with the JWKS key")
	}
}
