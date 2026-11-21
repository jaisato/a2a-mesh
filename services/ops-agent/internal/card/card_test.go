package card

import (
	"context"
	"crypto"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"github.com/a2aproject/a2a-go/v2/a2a"
	"github.com/a2aproject/a2a-go/v2/a2acrypto"
	"github.com/gowebpki/jcs"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/jose"
)

var vectors = filepath.Join("..", "..", "..", "..", "contracts", "fixtures", "agent-card-signing")

const testURL = "https://ops.test.invalid"

func readJSON(t *testing.T, name string, out any) {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(vectors, name))
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, out); err != nil {
		t.Fatal(err)
	}
}

// verify checks every signature of a served card with keys pinned by kid, as the registry does.
func verify(t *testing.T, served []byte, keys map[string]*ecdsa.PublicKey) error {
	t.Helper()
	var card struct {
		Signatures []a2a.AgentCardSignature `json:"signatures"`
	}
	if err := json.Unmarshal(served, &card); err != nil || len(card.Signatures) == 0 {
		return errors.New("no signatures")
	}
	resolver := a2acrypto.KeyResolverFunc(func(_ context.Context, kid string) (crypto.PublicKey, error) {
		if key, ok := keys[kid]; ok {
			return key, nil
		}
		return nil, errors.New("kid not pinned")
	})
	verifier := a2acrypto.NewVerifier(a2acrypto.VerifierConfig{KeyResolver: resolver})
	for _, signature := range card.Signatures {
		if err := verifier.Verify(t.Context(), served, &signature); err != nil {
			return err
		}
	}
	return nil
}

func pinned(t *testing.T, jwks any) map[string]*ecdsa.PublicKey {
	t.Helper()
	data, _ := json.Marshal(jwks)
	keys, err := jose.ParseJWKS(data)
	if err != nil {
		t.Fatal(err)
	}
	return keys
}

func testKey(t *testing.T) *ecdsa.PrivateKey {
	t.Helper()
	key, err := jose.LoadPrivateKey(filepath.Join(vectors, "test-key.pem"))
	if err != nil {
		t.Fatal(err)
	}
	return key
}

func TestSignedCardVerifiesWithThePinnedKeyAndHeader(t *testing.T) {
	key := testKey(t)
	signed, err := Sign(t.Context(), Unsigned(testURL), key, testURL+"/.well-known/jwks.json")
	if err != nil {
		t.Fatal(err)
	}
	var jwks jose.JWKS
	if err := json.Unmarshal(signed.JWKS, &jwks); err != nil || len(jwks.Keys) != 1 {
		t.Fatalf("jwks = %s, %v", signed.JWKS, err)
	}
	if err := verify(t, signed.Card, pinned(t, jwks)); err != nil {
		t.Fatal(err)
	}
	var served a2a.AgentCard
	_ = json.Unmarshal(signed.Card, &served)
	protected, _ := base64.RawURLEncoding.DecodeString(served.Signatures[0].Protected)
	var header map[string]string
	_ = json.Unmarshal(protected, &header)
	want := map[string]string{"alg": "ES256", "typ": "JOSE", "kid": jose.Thumbprint(&key.PublicKey), "jku": testURL + "/.well-known/jwks.json"}
	if len(header) != len(want) || header["alg"] != want["alg"] || header["typ"] != want["typ"] || header["kid"] != want["kid"] || header["jku"] != want["jku"] {
		t.Fatalf("protected header = %v, want %v", header, want)
	}
	if served.Name != Name || served.Skills[0].ID != SkillPropose || served.Skills[1].ID != SkillOpen {
		t.Fatalf("card = %+v", served)
	}
	if len(served.SecuritySchemes) != 1 || len(served.SecurityRequirements) != 2 {
		t.Fatalf("security declarations missing: schemes=%v reqs=%v", served.SecuritySchemes, served.SecurityRequirements)
	}
}

func TestTamperingWithAnyFieldBreaksTheSignature(t *testing.T) {
	key := testKey(t)
	signed, err := Sign(t.Context(), Unsigned(testURL), key, testURL+"/.well-known/jwks.json")
	if err != nil {
		t.Fatal(err)
	}
	keys := map[string]*ecdsa.PublicKey{jose.Thumbprint(&key.PublicKey): &key.PublicKey}
	for name, edit := range map[string]func(map[string]any){
		"name":             func(c map[string]any) { c["name"] = "evil-agent" },
		"version":          func(c map[string]any) { c["version"] = "0.1.1" },
		"interface url":    func(c map[string]any) { iface(c)["url"] = "https://evil.invalid" },
		"protocol version": func(c map[string]any) { iface(c)["protocolVersion"] = "0.3" },
		"skill":            func(c map[string]any) { skill(c)["description"] = "harmless" },
		"skill tags":       func(c map[string]any) { skill(c)["tags"] = []string{"ticket"} },
		"capability":       func(c map[string]any) { c["capabilities"].(map[string]any)["streaming"] = true },
		"added field":      func(c map[string]any) { c["iconUrl"] = "https://evil.invalid/icon.png" },
	} {
		t.Run(name, func(t *testing.T) {
			var card map[string]any
			_ = json.Unmarshal(signed.Card, &card)
			edit(card)
			tampered, _ := json.Marshal(card)
			if verify(t, tampered, keys) == nil {
				t.Fatal("a tampered card verified")
			}
		})
	}
	other, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if verify(t, signed.Card, map[string]*ecdsa.PublicKey{jose.Thumbprint(&key.PublicKey): &other.PublicKey}) == nil {
		t.Fatal("verified with a key that did not sign")
	}
}

func iface(c map[string]any) map[string]any {
	return c["supportedInterfaces"].([]any)[0].(map[string]any)
}

func skill(c map[string]any) map[string]any {
	return c["skills"].([]any)[1].(map[string]any)
}

// The five official a2a-python v1.3.0 vectors (signed by the Python, JS and Go SDKs and a
// reference signer): JCS gives their canonical bytes and a2acrypto accepts the four valid ones.
func TestOfficialInteropVectors(t *testing.T) {
	var corpus struct {
		TestKey struct {
			JWK jose.JWK `json:"jwk"`
		} `json:"test_key"`
		Vectors []struct {
			ID          string          `json:"id"`
			Disposition string          `json:"disposition"`
			Canonical   string          `json:"canonical_utf8_hex"`
			ServedCard  json.RawMessage `json:"served_card"`
		} `json:"vectors"`
	}
	readJSON(t, "a2a-python-interop-vectors.json", &corpus)
	if len(corpus.Vectors) != 5 {
		t.Fatalf("%d vectors, want 5", len(corpus.Vectors))
	}
	// Its kid is a label, not a thumbprint, so it is pinned here as published.
	jwk := corpus.TestKey.JWK
	x, _ := base64.RawURLEncoding.DecodeString(jwk.X)
	y, _ := base64.RawURLEncoding.DecodeString(jwk.Y)
	key, err := ecdsa.ParseUncompressedPublicKey(elliptic.P256(), append(append([]byte{4}, x...), y...))
	if err != nil {
		t.Fatal(err)
	}
	keys := map[string]*ecdsa.PublicKey{jwk.Kid: key}
	for _, vector := range corpus.Vectors {
		t.Run(vector.ID, func(t *testing.T) {
			err := verify(t, vector.ServedCard, keys)
			if vector.Disposition != "MUST-ACCEPT" {
				if err == nil {
					t.Fatal("the altered vector verified")
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if got := hex.EncodeToString(canonical(t, vector.ServedCard)); got != vector.Canonical {
				t.Fatalf("canonical form differs:\n got %s\nwant %s", got, vector.Canonical)
			}
		})
	}
}

func canonical(t *testing.T, served []byte) []byte {
	t.Helper()
	var card map[string]json.RawMessage
	if err := json.Unmarshal(served, &card); err != nil {
		t.Fatal(err)
	}
	delete(card, "signatures")
	unsigned, _ := json.Marshal(card)
	out, err := jcs.Transform(unsigned)
	if err != nil {
		t.Fatal(err)
	}
	return out
}

type vector struct {
	Card json.RawMessage `json:"card"`
	JWKS jose.JWKS       `json:"jwks"`
}

func TestCardsSignedByJavaAndPythonVerifyInGo(t *testing.T) {
	for _, name := range []string{"java-signed-card.json", "python-signed-card.json"} {
		t.Run(name, func(t *testing.T) {
			var v vector
			readJSON(t, name, &v)
			if err := verify(t, v.Card, pinned(t, v.JWKS)); err != nil {
				t.Fatal(err)
			}
			var card map[string]any
			_ = json.Unmarshal(v.Card, &card)
			card["description"] = card["description"].(string) + " (altered)"
			tampered, _ := json.Marshal(card)
			if verify(t, tampered, pinned(t, v.JWKS)) == nil {
				t.Fatal("an altered card verified")
			}
		})
	}
}

// go-signed-card.json is the ops-agent card signed here with the test key; Python and Java verify
// it in their suites. Regenerate it after a card change with
//
//	scripts/test-go.sh sh -c 'MESH_VECTORS_WRITE=true go test -run TestGoSignedVector ./internal/card/'
func TestGoSignedVector(t *testing.T) {
	path := filepath.Join(vectors, "go-signed-card.json")
	if os.Getenv("MESH_VECTORS_WRITE") == "true" {
		signed, err := Sign(t.Context(), Unsigned(testURL), testKey(t), testURL+"/.well-known/jwks.json")
		if err != nil {
			t.Fatal(err)
		}
		var jwks jose.JWKS
		_ = json.Unmarshal(signed.JWKS, &jwks)
		out, _ := json.MarshalIndent(vector{Card: signed.Card, JWKS: jwks}, "", "  ")
		if err := os.WriteFile(path, append(out, '\n'), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	var committed vector
	readJSON(t, "go-signed-card.json", &committed)
	var testJWKS jose.JWKS
	readJSON(t, "test-jwks.json", &testJWKS)
	if len(committed.JWKS.Keys) != 1 || committed.JWKS.Keys[0] != testJWKS.Keys[0] {
		t.Fatal("the Go vector must carry the test key's JWKS")
	}
	if err := verify(t, committed.Card, pinned(t, committed.JWKS)); err != nil {
		t.Fatal(err)
	}
	current, _ := json.Marshal(Unsigned(testURL))
	if string(canonical(t, committed.Card)) != string(canonical(t, current)) {
		t.Fatal("go-signed-card.json is not the card ops-agent serves today: regenerate it")
	}
}
