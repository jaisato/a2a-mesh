package approval

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/contracts"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/jose"
)

// The cross-language vector: an approval minted in Python with PyJWT, as the console will mint
// them (scripts/gen-approval-vectors.py), verified here with the vector's clock.
func TestPythonMintedApprovalVector(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "..", "contracts", "fixtures", "approval-signing", "vectors.json"))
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
