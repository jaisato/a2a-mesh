package jose

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

var signing = filepath.Join("..", "..", "..", "..", "contracts", "fixtures", "agent-card-signing")

// The thumbprint Python (a2a_mesh.security) and Java (Nimbus) compute for the test key.
const testKid = "H5uNGL0MU30rxvN7ONiSh91blQ2LTBO6GRu916p4CqM"

func TestThumbprintMatchesPythonAndJava(t *testing.T) {
	key, err := LoadPrivateKey(filepath.Join(signing, "test-key.pem"))
	if err != nil {
		t.Fatal(err)
	}
	if got := Thumbprint(&key.PublicKey); got != testKid {
		t.Fatalf("thumbprint = %s, want %s", got, testKid)
	}
	data, err := os.ReadFile(filepath.Join(signing, "test-jwks.json"))
	if err != nil {
		t.Fatal(err)
	}
	keys, err := ParseJWKS(data)
	if err != nil || len(keys) != 1 || !keys[testKid].Equal(&key.PublicKey) {
		t.Fatalf("keys = %v, %v", keys, err)
	}
	var committed JWKS
	_ = json.Unmarshal(data, &committed)
	if PublicJWK(&key.PublicKey) != committed.Keys[0] {
		t.Fatalf("PublicJWK = %+v, want the committed %+v", PublicJWK(&key.PublicKey), committed.Keys[0])
	}
}

func writePEM(t *testing.T, blockType string, der []byte) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "key.pem")
	if err := os.WriteFile(path, pem.EncodeToMemory(&pem.Block{Type: blockType, Bytes: der}), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestLoadPrivateKeyRefusesAnythingButPKCS8P256(t *testing.T) {
	p384, _ := ecdsa.GenerateKey(elliptic.P384(), rand.Reader)
	der384, _ := x509.MarshalPKCS8PrivateKey(p384)
	p256, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	sec1, _ := x509.MarshalECPrivateKey(p256)
	garbage := filepath.Join(t.TempDir(), "garbage.pem")
	_ = os.WriteFile(garbage, []byte("not a key"), 0o600)
	for name, path := range map[string]string{
		"missing file":   filepath.Join(t.TempDir(), "absent.pem"),
		"not pem":        garbage,
		"sec1 not pkcs8": writePEM(t, "EC PRIVATE KEY", sec1),
		"bad pkcs8":      writePEM(t, "PRIVATE KEY", []byte{1, 2, 3}),
		"p-384":          writePEM(t, "PRIVATE KEY", der384),
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := LoadPrivateKey(path); err == nil {
				t.Fatal("want an error")
			}
		})
	}
	der256, _ := x509.MarshalPKCS8PrivateKey(p256)
	if key, err := LoadPrivateKey(writePEM(t, "PRIVATE KEY", der256)); err != nil || !key.Equal(p256) {
		t.Fatalf("a P-256 PKCS#8 key must load: %v", err)
	}
}

func TestParseJWKSRefusesKeysItCannotPin(t *testing.T) {
	key, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	good := PublicJWK(&key.PublicKey)
	other, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	set := func(edit func(*JWK)) []byte {
		jwk := good
		edit(&jwk)
		data, _ := json.Marshal(JWKS{Keys: []JWK{jwk}})
		return data
	}
	twice, _ := json.Marshal(JWKS{Keys: []JWK{good, good}})
	for name, data := range map[string][]byte{
		"not json":       []byte("{"),
		"no keys":        []byte(`{"keys": []}`),
		"rsa":            set(func(k *JWK) { k.Kty = "RSA" }),
		"p-384":          set(func(k *JWK) { k.Crv = "P-384" }),
		"another alg":    set(func(k *JWK) { k.Alg = "ES384" }),
		"encryption use": set(func(k *JWK) { k.Use = "enc" }),
		"padded x":       set(func(k *JWK) { k.X += "=" }),
		"short y":        set(func(k *JWK) { k.Y = k.Y[:20] }),
		"off the curve":  set(func(k *JWK) { k.Y = PublicJWK(&other.PublicKey).Y }),
		"kid of another": set(func(k *JWK) { k.Kid = Thumbprint(&other.PublicKey) }),
		"free-form kid":  set(func(k *JWK) { k.Kid = "console-2026" }),
		"repeated kid":   twice,
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := ParseJWKS(data); err == nil {
				t.Fatal("want an error")
			}
		})
	}
	minimal := set(func(k *JWK) { k.Use, k.Alg = "", "" })
	if keys, err := ParseJWKS(minimal); err != nil || !keys[good.Kid].Equal(&key.PublicKey) {
		t.Fatalf("use and alg are optional: %v", err)
	}
	if len(good.Kid) != 43 {
		t.Fatalf("a SHA-256 thumbprint is 43 base64url characters, got %q", good.Kid)
	}
}

func TestTestOnlyMarker(t *testing.T) {
	key, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	plain := PublicJWK(&key.PublicKey)
	marked := plain
	marked.TestOnly = true
	for want, set := range map[bool]JWKS{false: {Keys: []JWK{plain}}, true: {Keys: []JWK{plain, marked}}} {
		data, _ := json.Marshal(set)
		if got := TestOnly(data); got != want {
			t.Errorf("TestOnly(%s) = %v, want %v", data, got, want)
		}
	}
	data, _ := json.Marshal(JWKS{Keys: []JWK{marked}})
	if keys, err := ParseJWKS(data); err != nil || len(keys) != 1 {
		t.Fatalf("a marked key still parses: %v", err)
	}
	if _, err := ParseJWKS([]byte(strings.Replace(string(data), "true", `"yes"`, 1))); err == nil {
		t.Fatal("a marker that is not a boolean must not parse")
	}
}
