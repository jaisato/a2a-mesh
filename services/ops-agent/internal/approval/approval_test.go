package approval

import (
	"crypto/ecdsa"
	"encoding/base64"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/approvaltest"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/contracts"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/jose"
)

var now = time.Unix(1795158600, 0)

var binding = Binding{
	Skill: "open_ticket", ActionID: "act-r2n-ticket", IncidentID: "rp-20261120-0742-r2n",
	PayloadSHA256: "a6bc90c13d4c39c0d75b9597a4d2f22c6e4f5ada9eaa40782ec3e7aa0039c461",
}

func verifier(t *testing.T, keys ...*approvaltest.Key) *Verifier {
	t.Helper()
	validator, err := contracts.New()
	if err != nil {
		t.Fatal(err)
	}
	pinned := map[string]*ecdsa.PublicKey{}
	for _, key := range keys {
		pinned[key.Kid] = &key.Private.PublicKey
	}
	return NewVerifier(pinned, validator, "ops-agent", func() time.Time { return now })
}

func claims() map[string]any {
	return approvaltest.Claims(now, "ops-agent", "act-r2n-ticket", "rp-20261120-0742-r2n", binding.PayloadSHA256)
}

func TestAValidTokenReturnsItsClaims(t *testing.T) {
	key := approvaltest.NewKey(t)
	token := key.Sign(t, approvaltest.Header(key.Kid), claims())

	got, err := verifier(t, key).Verify(token, binding)
	if err != nil {
		t.Fatal(err)
	}
	if got.JTI == "" || got.Act.PayloadSHA256 != binding.PayloadSHA256 || got.Act.Skill != "open_ticket" {
		t.Fatalf("claims = %+v", got)
	}
}

func encode(v any) string {
	data, _ := json.Marshal(v)
	return base64.RawURLEncoding.EncodeToString(data)
}

// The verification matrix: every way a token can fail, each with its own fixed reason code.
func TestVerificationMatrix(t *testing.T) {
	key, stranger := approvaltest.NewKey(t), approvaltest.NewKey(t)
	valid := key.Sign(t, approvaltest.Header(key.Kid), claims())
	parts := strings.Split(valid, ".")
	with := func(edit func(map[string]any)) string {
		c := claims()
		edit(c)
		return key.Sign(t, approvaltest.Header(key.Kid), c)
	}
	act := func(field string, value any) string {
		return with(func(c map[string]any) { c["act"].(map[string]any)[field] = value })
	}
	header := func(edit func(map[string]any)) string {
		h := approvaltest.Header(key.Kid)
		edit(h)
		return key.Sign(t, h, claims())
	}
	unix := func(d time.Duration) int64 { return now.Add(d).Unix() }
	other := binding
	other.PayloadSHA256 = strings.Repeat("0", 64)

	cases := []struct {
		name    string
		token   string
		binding Binding
		want    Rejection
	}{
		{"malformed: two segments", parts[0] + "." + parts[1], binding, Malformed},
		{"malformed: four segments", valid + ".x", binding, Malformed},
		{"malformed: header not base64url", "*" + valid, binding, Malformed},
		{"malformed: padded payload", parts[0] + "." + parts[1] + "=." + parts[2], binding, Malformed},
		{"malformed: header not json", encode("x")[:2] + "." + parts[1] + "." + parts[2], binding, Malformed},
		{"malformed: critical header", header(func(h map[string]any) { h["crit"] = []string{"exp"} }), binding, Malformed},
		{"malformed: short signature", parts[0] + "." + parts[1] + "." + parts[2][:40], binding, Malformed},
		{"wrong alg: none", encode(map[string]any{"alg": "none", "kid": key.Kid}) + "." + parts[1] + "." + parts[2], binding, Algorithm},
		{"wrong alg: HS256", header(func(h map[string]any) { h["alg"] = "HS256" }), binding, Algorithm},
		{"wrong alg: ES384", header(func(h map[string]any) { h["alg"] = "ES384" }), binding, Algorithm},
		{"wrong alg: missing", header(func(h map[string]any) { delete(h, "alg") }), binding, Algorithm},
		{"unknown kid", stranger.Sign(t, approvaltest.Header(stranger.Kid), claims()), binding, UnknownKey},
		{"pinned kid, other key", stranger.Sign(t, approvaltest.Header(key.Kid), claims()), binding, Signature},
		{"tampered claims", parts[0] + "." + encode(func() map[string]any {
			c := claims()
			c["roles"] = []string{"incident-approver", "admin"}
			return c
		}()) + "." + parts[2], binding, Signature},
		{"claims not json", key.SignRaw(t, approvaltest.Header(key.Kid), []byte("{")), binding, Claims},
		{"claims off contract", with(func(c map[string]any) { c["scope"] = "all" }), binding, Claims},
		{"claims without jti", with(func(c map[string]any) { delete(c, "jti") }), binding, Claims},
		{"expired beyond the skew", with(func(c map[string]any) { c["iat"], c["exp"] = unix(-15*time.Minute), unix(-61*time.Second) }), binding, Expired},
		{"expired exactly at the skew", with(func(c map[string]any) { c["iat"], c["exp"] = unix(-15*time.Minute), unix(-60*time.Second) }), binding, Expired},
		{"issued in the future", with(func(c map[string]any) { c["iat"], c["exp"] = unix(2*time.Minute), unix(10*time.Minute) }), binding, NotYetValid},
		{"too long-lived", with(func(c map[string]any) { c["iat"], c["exp"] = unix(-time.Minute), unix(-time.Minute+901*time.Second) }), binding, Lifetime},
		{"exp before iat", with(func(c map[string]any) { c["iat"], c["exp"] = unix(time.Minute), unix(30*time.Second) }), binding, Lifetime},
		{"wrong audience", with(func(c map[string]any) { c["aud"] = []string{"comms-agent"} }), binding, Audience},
		{"missing role", with(func(c map[string]any) { c["roles"] = []string{"incident-viewer"} }), binding, Role},
		{"wrong skill", act("skill", "publish_notice"), binding, Skill},
		{"wrong action", act("action_id", "act-r2n-notice"), binding, Action},
		{"wrong incident", act("incident_id", "rp-20261120-0800-r1"), binding, Incident},
		{"tampered payload", valid, other, Payload},
	}
	v := verifier(t, key)
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			_, err := v.Verify(c.token, c.binding)
			if err != c.want {
				t.Fatalf("err = %v, want %s", err, c.want)
			}
			if strings.Contains(err.Error(), c.token[:min(len(c.token), 12)]) {
				t.Fatal("the reason must not echo the token")
			}
		})
	}
}

func TestBoundariesThatStillVerify(t *testing.T) {
	key := approvaltest.NewKey(t)
	v := verifier(t, key, approvaltest.NewKey(t))
	unix := func(d time.Duration) int64 { return now.Add(d).Unix() }
	for name, edit := range map[string]func(map[string]any){
		"exactly 900 s long":             func(c map[string]any) { c["iat"], c["exp"] = unix(-time.Minute), unix(14*time.Minute) },
		"expired 59 s ago, within skew":  func(c map[string]any) { c["iat"], c["exp"] = unix(-10*time.Minute), unix(-59*time.Second) },
		"issued 60 s ahead, within skew": func(c map[string]any) { c["iat"], c["exp"] = unix(time.Minute), unix(10*time.Minute) },
		"several audiences and roles": func(c map[string]any) {
			c["aud"], c["roles"] = []string{"comms-agent", "ops-agent"}, []string{"viewer", "incident-approver"}
		},
		"integral iat written as decimal": func(c map[string]any) { c["iat"] = json.Number("1795158540.0") },
	} {
		t.Run(name, func(t *testing.T) {
			c := claims()
			edit(c)
			if _, err := v.Verify(key.Sign(t, approvaltest.Header(key.Kid), c), binding); err != nil {
				t.Fatal(err)
			}
		})
	}
	h := approvaltest.Header(key.Kid)
	h["jku"] = "https://attacker.invalid/jwks.json"
	if _, err := v.Verify(key.Sign(t, h, claims()), binding); err != nil {
		t.Fatalf("jku is ignored, the pinned key decides: %v", err)
	}
}

func TestPinnedKeysComeFromAJWKSFile(t *testing.T) {
	key := approvaltest.NewKey(t)
	keys, err := jose.ParseJWKS(key.JWKS(t))
	if err != nil {
		t.Fatal(err)
	}
	validator, _ := contracts.New()
	v := NewVerifier(keys, validator, "ops-agent", func() time.Time { return now })
	if _, err := v.Verify(key.Sign(t, approvaltest.Header(key.Kid), claims()), binding); err != nil {
		t.Fatal(err)
	}
}
