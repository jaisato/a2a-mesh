// Package approval verifies the human approval token (compact JWS, ES256) that open_ticket needs
// before any side effect: signature by a pinned key, approval-claims.v1, and a binding to the exact
// action, incident and payload. Failures are fixed reason codes that never echo the token.
package approval

import (
	"crypto/ecdsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"math/big"
	"slices"
	"strings"
	"time"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/contracts"
)

// The rules approval-claims.v1 cannot express (contracts/README.md).
const (
	MaxClockSkew = 60 * time.Second
	MaxLifetime  = 900 // seconds between iat and exp
	ApproverRole = "incident-approver"
)

// Rejection is a fixed reason code: safe to log and to return to the caller.
type Rejection string

func (r Rejection) Error() string { return string(r) }

// The reason codes, in the order Verify checks them.
const (
	Malformed   Rejection = "approval_malformed"
	Algorithm   Rejection = "approval_algorithm"
	UnknownKey  Rejection = "approval_unknown_key"
	Signature   Rejection = "approval_signature"
	Claims      Rejection = "approval_claims"
	Expired     Rejection = "approval_expired"
	NotYetValid Rejection = "approval_not_yet_valid"
	Lifetime    Rejection = "approval_lifetime"
	Audience    Rejection = "approval_audience"
	Role        Rejection = "approval_role"
	Skill       Rejection = "approval_skill"
	Action      Rejection = "approval_action"
	Incident    Rejection = "approval_incident"
	Payload     Rejection = "approval_payload"
	JTIReused   Rejection = "approval_jti_reused" // raised by the ticket store, which owns the jti
)

const signatureSize = 64 // ES256: R || S, 32 bytes each

var b64 = base64.RawURLEncoding.Strict()

// Binding is what the token must name: the action being executed, its incident and the JCS
// SHA-256 of the payload exactly as received.
type Binding struct {
	Skill, ActionID, IncidentID, PayloadSHA256 string
}

// Verifier checks tokens for one agent (the audience) against pinned keys; the jku header and any
// key URL are ignored, nothing is fetched.
type Verifier struct {
	keys      map[string]*ecdsa.PublicKey
	validator *contracts.Validator
	audience  string
	now       func() time.Time
}

// NewVerifier pins keys (kid → key, see jose.ParseJWKS) for tokens addressed to audience.
func NewVerifier(keys map[string]*ecdsa.PublicKey, validator *contracts.Validator, audience string, now func() time.Time) *Verifier {
	return &Verifier{keys: keys, validator: validator, audience: audience, now: now}
}

// header reads the protected header as Python and Java do: a JSON object with no duplicate members
// (strict parser), exact member names (RFC 7515; encoding/json would match "CRIT" or "ALG" to the
// fields), no crit, and alg and kid either strings or absent, null counting as absent.
func header(raw []byte) (alg, kid string, ok bool) {
	var members map[string]json.RawMessage
	if contracts.CheckJSON(raw) != nil || json.Unmarshal(raw, &members) != nil || members == nil {
		return "", "", false
	}
	if _, critical := members["crit"]; critical {
		return "", "", false
	}
	alg, okAlg := optionalString(members["alg"])
	kid, okKid := optionalString(members["kid"])
	return alg, kid, okAlg && okKid
}

func optionalString(raw json.RawMessage) (string, bool) {
	if raw == nil || string(raw) == "null" {
		return "", true
	}
	var value string
	return value, json.Unmarshal(raw, &value) == nil
}

func decodeSegment(segment string) ([]byte, bool) {
	// Go's base64.Strict still strips CR and LF, unlike Python and Java; refuse them explicitly.
	if strings.ContainsAny(segment, "\r\n") {
		return nil, false
	}
	data, err := b64.DecodeString(segment)
	return data, err == nil
}

// Verify returns the claims of a token that is signed by a pinned key, valid now and bound to b,
// or a Rejection. The jti is returned unchecked: single use is the ticket store's job, atomically
// with the ticket. When expiry is the one failure (signature, claims, audience, role and binding
// all hold) it returns the claims together with Expired: the caller may then look the jti up,
// read-only, and answer a redelivery of what it already did with the first result (ADR-0006);
// Expired still authorises nothing new.
func (v *Verifier) Verify(token string, b Binding) (contracts.ApprovalClaims, error) {
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		return contracts.ApprovalClaims{}, Malformed
	}
	rawHeader, okHeader := decodeSegment(parts[0])
	payload, okPayload := decodeSegment(parts[1])
	signature, okSignature := decodeSegment(parts[2])
	if !okHeader || !okPayload || !okSignature || len(signature) != signatureSize {
		return contracts.ApprovalClaims{}, Malformed
	}
	alg, kid, ok := header(rawHeader)
	if !ok {
		return contracts.ApprovalClaims{}, Malformed
	}
	if alg != "ES256" {
		return contracts.ApprovalClaims{}, Algorithm
	}
	key, ok := v.keys[kid]
	if !ok {
		return contracts.ApprovalClaims{}, UnknownKey
	}
	digest := sha256.Sum256([]byte(parts[0] + "." + parts[1]))
	r, s := new(big.Int).SetBytes(signature[:32]), new(big.Int).SetBytes(signature[32:])
	if !ecdsa.Verify(key, digest[:], r, s) {
		return contracts.ApprovalClaims{}, Signature
	}
	claims, err := contracts.Decode[contracts.ApprovalClaims](v.validator, "approval-claims.v1", payload)
	if err != nil {
		return contracts.ApprovalClaims{}, Claims
	}
	now := v.now()
	expired := !now.Before(time.Unix(claims.Exp, 0).Add(MaxClockSkew))
	var rejection Rejection
	switch {
	case time.Unix(claims.IAT, 0).After(now.Add(MaxClockSkew)):
		rejection = NotYetValid
	case claims.Exp <= claims.IAT || claims.Exp-claims.IAT > MaxLifetime:
		rejection = Lifetime
	case !slices.Contains(claims.Audience, v.audience):
		rejection = Audience
	case !slices.Contains(claims.Roles, ApproverRole):
		rejection = Role
	case claims.Act.Skill != b.Skill:
		rejection = Skill
	case claims.Act.ActionID != b.ActionID:
		rejection = Action
	case claims.Act.IncidentID != b.IncidentID:
		rejection = Incident
	case claims.Act.PayloadSHA256 != b.PayloadSHA256:
		rejection = Payload
	}
	switch {
	case expired && rejection == "":
		return claims, Expired // bound but expired: only a read-only lookup may follow
	case expired:
		return contracts.ApprovalClaims{}, Expired
	case rejection != "":
		return contracts.ApprovalClaims{}, rejection
	}
	return claims, nil
}
