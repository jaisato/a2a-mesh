package approval

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/approvaltest"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/contracts"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/jose"
)

var signingDir = filepath.Join("..", "..", "..", "..", "contracts", "fixtures", "approval-signing")

// The cross-language vector: an approval minted in Python with PyJWT, as the console will mint
// them (scripts/gen-approval-vectors.py), verified here with the vector's clock.
func TestPythonMintedApprovalVector(t *testing.T) {
	data, err := os.ReadFile(filepath.Join(signingDir, "vectors.json"))
	if err != nil {
		t.Fatal(err)
	}
	var vector struct {
		Now           int64           `json:"now"`
		Proposal      json.RawMessage `json:"proposal"`
		PayloadSHA256 string          `json:"payload_sha256"`
		JWKS          json.RawMessage `json:"jwks"`
		Approval      string          `json:"approval"`
	}
	if err := json.Unmarshal(data, &vector); err != nil {
		t.Fatal(err)
	}
	if !jose.TestOnly(vector.JWKS) {
		t.Fatal("the vector's key must be marked test-only")
	}
	keys, err := jose.ParseJWKS(vector.JWKS)
	if err != nil {
		t.Fatal(err)
	}
	validator, _ := contracts.New()
	at := func(now time.Time) *Verifier {
		return NewVerifier(keys, validator, "ops-agent", func() time.Time { return now })
	}
	now := time.Unix(vector.Now, 0)
	bindingOf := func(proposal []byte) Binding {
		hash, err := contracts.CanonicalSHA256(proposal)
		if err != nil {
			t.Fatal(err)
		}
		var p contracts.TicketProposal
		_ = json.Unmarshal(proposal, &p)
		return Binding{Skill: "open_ticket", ActionID: p.ActionID, IncidentID: p.IncidentID, PayloadSHA256: hash}
	}
	binding := bindingOf(vector.Proposal)
	if binding.PayloadSHA256 != vector.PayloadSHA256 {
		t.Fatalf("Go hashes the proposal to %s, Python to %s", binding.PayloadSHA256, vector.PayloadSHA256)
	}
	claims, err := at(now).Verify(vector.Approval, binding)
	if err != nil || claims.Act.PayloadSHA256 != vector.PayloadSHA256 || claims.JTI == "" {
		t.Fatalf("claims = %+v, %v", claims, err)
	}

	parts := strings.Split(vector.Approval, ".")
	payload, _ := base64.RawURLEncoding.DecodeString(parts[1])
	altered := base64.RawURLEncoding.EncodeToString(bytes.Replace(payload, []byte(`"approver-test"`), []byte(`"approver-evil"`), 1))
	tampered := bytes.Replace(vector.Proposal, []byte(`"P2"`), []byte(`"P1"`), 1)
	for name, c := range map[string]struct {
		token   string
		binding Binding
		now     time.Time
		want    Rejection
	}{
		"proposal altered after approval": {vector.Approval, bindingOf(tampered), now, Payload},
		"claims altered":                  {parts[0] + "." + altered + "." + parts[2], binding, now, Signature},
		"presented after expiry":          {vector.Approval, binding, now.Add(16 * time.Minute), Expired},
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := at(c.now).Verify(c.token, c.binding); err != c.want {
				t.Fatalf("err = %v, want %s", err, c.want)
			}
		})
	}
}

// The shared verification matrix (scripts/gen-approval-vectors.py): Python and Java comms assert the
// same result for every case.
func TestApprovalMatrix(t *testing.T) {
	data, err := os.ReadFile(filepath.Join(signingDir, "matrix.json"))
	if err != nil {
		t.Fatal(err)
	}
	var matrix struct {
		JWKS     json.RawMessage            `json:"jwks"`
		Payloads map[string]json.RawMessage `json:"payloads"`
		Cases    []struct {
			Name, Token, Audience, Skill, Payload, Want string
			ActionID                                    string `json:"action_id"`
			IncidentID                                  string `json:"incident_id"`
			Now                                         int64
			Lookup                                      bool
		} `json:"cases"`
	}
	if err := json.Unmarshal(data, &matrix); err != nil {
		t.Fatal(err)
	}
	keys, err := jose.ParseJWKS(matrix.JWKS)
	if err != nil {
		t.Fatal(err)
	}
	validator, _ := contracts.New()
	wanted := map[string]bool{}
	for _, c := range matrix.Cases {
		wanted[c.Want] = true
		t.Run(c.Name, func(t *testing.T) {
			hash, err := contracts.CanonicalSHA256(matrix.Payloads[c.Payload])
			if err != nil {
				t.Fatal(err)
			}
			v := NewVerifier(keys, validator, c.Audience, func() time.Time { return time.Unix(c.Now, 0) })
			claims, err := v.Verify(c.Token, Binding{Skill: c.Skill, ActionID: c.ActionID, IncidentID: c.IncidentID, PayloadSHA256: hash})
			got := "ok"
			if err != nil {
				got = err.Error()
			}
			if got != c.Want {
				t.Fatalf("got %s, want %s", got, c.Want)
			}
			if err != nil && (claims.JTI != "") != c.Lookup {
				t.Fatalf("claims given for a lookup: %v, want %v", claims.JTI != "", c.Lookup)
			}
		})
	}
	if len(wanted) != 15 { // ok and the 14 reason codes Verify returns
		t.Fatalf("the matrix covers %d results, want 15", len(wanted))
	}
}

// go-approval.json is a publish_notice approval minted here with the test approver key; Python and
// Java verify it. Regenerate it with
//
//	scripts/test-go.sh sh -c 'MESH_VECTORS_WRITE=true go test -run TestGoMintedApprovalVector ./internal/approval/'
func TestGoMintedApprovalVector(t *testing.T) {
	path := filepath.Join(signingDir, "go-approval.json")
	notice, err := os.ReadFile(filepath.Join(signingDir, "..", "notice-draft.v1", "valid", "r2n-ca.json"))
	if err != nil {
		t.Fatal(err)
	}
	hash, err := contracts.CanonicalSHA256(notice)
	if err != nil {
		t.Fatal(err)
	}
	const now, actionID, incidentID = 1795158600, "act-r2n-notice-ca", "rp-20261120-0742-r2n"
	if os.Getenv("MESH_VECTORS_WRITE") == "true" {
		key := testApprover(t)
		claims := approvaltest.Claims(time.Unix(now, 0), "comms-agent", actionID, incidentID, hash)
		claims["act"].(map[string]any)["skill"] = "publish_notice"
		claims["jti"] = "3f9d2c71-8b4e-4a6d-9c1f-2e7b5a8d4c60"
		out, _ := json.MarshalIndent(map[string]any{
			"_comment":       "TEST-ONLY approver key: a publish_notice approval minted in Go, verified in Python and Java.",
			"now":            now,
			"notice":         json.RawMessage(notice),
			"payload_sha256": hash,
			"approval":       key.Sign(t, approvaltest.Header(key.Kid), claims),
		}, "", "  ")
		if err := os.WriteFile(path, append(out, '\n'), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var vector struct {
		Now           int64  `json:"now"`
		PayloadSHA256 string `json:"payload_sha256"`
		Approval      string `json:"approval"`
	}
	if err := json.Unmarshal(data, &vector); err != nil {
		t.Fatal(err)
	}
	jwks, _ := os.ReadFile(filepath.Join(signingDir, "matrix.json"))
	var matrix struct {
		JWKS json.RawMessage `json:"jwks"`
	}
	_ = json.Unmarshal(jwks, &matrix)
	keys, err := jose.ParseJWKS(matrix.JWKS)
	if err != nil {
		t.Fatal(err)
	}
	validator, _ := contracts.New()
	v := NewVerifier(keys, validator, "comms-agent", func() time.Time { return time.Unix(vector.Now, 0) })
	binding := Binding{Skill: "publish_notice", ActionID: actionID, IncidentID: incidentID, PayloadSHA256: hash}
	if vector.PayloadSHA256 != hash {
		t.Fatal("go-approval.json is not over the notice fixture r2n-ca: regenerate it")
	}
	if _, err := v.Verify(vector.Approval, binding); err != nil {
		t.Fatal(err)
	}
}

// testApprover is the committed TEST-ONLY approver key (contracts/fixtures/approval-signing).
func testApprover(t *testing.T) *approvaltest.Key {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(signingDir, "test-approver-key.pem"))
	if err != nil {
		t.Fatal(err)
	}
	block, _ := pem.Decode(data)
	parsed, err := x509.ParsePKCS8PrivateKey(block.Bytes)
	if err != nil {
		t.Fatal(err)
	}
	private := parsed.(*ecdsa.PrivateKey)
	return &approvaltest.Key{Private: private, Kid: jose.Thumbprint(&private.PublicKey)}
}
