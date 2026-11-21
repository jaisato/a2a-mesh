// Package card builds and signs the ops-agent Agent Card (ADR-0006): JWS ES256 over the RFC 8785
// form of the card as served, signed with a2acrypto, kid = RFC 7638 thumbprint and a jku that
// verifiers must never follow (they pin the key by kid).
package card

import (
	"context"
	"crypto/ecdsa"
	"encoding/json"
	"fmt"

	"github.com/a2aproject/a2a-go/v2/a2a"
	"github.com/a2aproject/a2a-go/v2/a2acrypto"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/jose"
)

// Name is the agent's name in the card, the registry and approval audiences.
const Name = "ops-agent"

// Version is the agent version the card advertises.
const Version = "0.1.0"

// The skill ids of the card; message metadata mesh.skill selects one.
const (
	SkillPropose = "propose_ticket"
	SkillOpen    = "open_ticket"
)

// OAuth2 scopes declared by the card and enforced by the server.
const (
	ScopePropose    = "a2a:propose_ticket"
	ScopeOpen       = "a2a:open_ticket"
	DefaultTokenURL = "https://auth.mesh.jasato.com/realms/mesh/protocol/openid-connect/token"
)

const jsonMode = "application/json"

// Unsigned is the card for an agent served at publicURL (no trailing slash). An optional tokenURL
// overrides DefaultTokenURL in the OAuth2 clientCredentials security scheme.
func Unsigned(publicURL string, tokenURL ...string) *a2a.AgentCard {
	tokURL := DefaultTokenURL
	if len(tokenURL) > 0 && tokenURL[0] != "" {
		tokURL = tokenURL[0]
	}
	modes := []string{jsonMode}
	return &a2a.AgentCard{
		Name: Name,
		Description: "Proposes and opens Rodalies support tickets with deterministic, auditable rules (no LLM). " +
			"Proposals are side-effect free; opening a ticket needs a human approval token bound to the exact proposal.",
		SupportedInterfaces: []*a2a.AgentInterface{
			{URL: publicURL, ProtocolBinding: a2a.TransportProtocolJSONRPC, ProtocolVersion: a2a.Version},
		},
		Version:            Version,
		Capabilities:       a2a.AgentCapabilities{Streaming: false, PushNotifications: false},
		DefaultInputModes:  modes,
		DefaultOutputModes: modes,
		SecuritySchemes: a2a.NamedSecuritySchemes{
			"oauth2": a2a.OAuth2SecurityScheme{
				Description: "Keycloak OAuth2 client credentials",
				Flows: a2a.ClientCredentialsOAuthFlow{
					TokenURL: tokURL,
					Scopes: map[string]string{
						ScopePropose: "Propose a deterministic support ticket (read-only)",
						ScopeOpen:    "Open an approved support ticket (side effect, requires human approval token)",
					},
				},
			},
		},
		SecurityRequirements: a2a.SecurityRequirementsOptions{
			{"oauth2": {ScopePropose}},
			{"oauth2": {ScopeOpen}},
		},
		Skills: []a2a.AgentSkill{
			{
				ID:   SkillPropose,
				Name: "Propose support ticket",
				Description: "Input: one data part with a propose-ticket-input.v1 payload and message metadata " +
					"mesh.skill=propose_ticket. Output: a completed task with one ticket-proposal.v1 data part " +
					"(category, priority and text from versioned rules; dedupe_key per incident and category) and " +
					"mesh.usage (usage.v1, model rules, zero tokens) in the task metadata. No side effect.",
				Tags:        []string{"ticket", "operations", "rodalies"},
				Examples:    []string{"Propose the ticket for incident rp-20261120-0742-r2n (R2N signalling fault), sent as a propose-ticket-input.v1 data part"},
				InputModes:  modes,
				OutputModes: modes,
			},
			{
				ID:   SkillOpen,
				Name: "Open support ticket (side effect)",
				Description: "SIDE EFFECT: opens a support ticket. Input: one data part with an open-ticket-input.v1 " +
					"payload (the exact ticket-proposal.v1 and the human approval token, JWS ES256 bound to it) and " +
					"message metadata mesh.skill=open_ticket. Output: a completed task with one ticket-ref.v1 data " +
					"part; idempotent by dedupe_key. Without a valid approval the task is rejected with a reason code.",
				Tags:        []string{"ticket", "operations", "side-effect", "requires-approval"},
				Examples:    []string{"Open the approved ticket proposal tkp-r2n-ticket, sent as an open-ticket-input.v1 data part with its approval token"},
				InputModes:  modes,
				OutputModes: modes,
			},
		},
	}
}

// Signed is what the agent serves: the card bytes exactly as signed, and the public JWKS.
type Signed struct {
	Card []byte
	JWKS []byte
}

// Sign signs card with key. The bytes signed (after JCS) are json.Marshal(card), the same bytes
// served without the signatures field.
func Sign(ctx context.Context, card *a2a.AgentCard, key *ecdsa.PrivateKey, jwksURL string) (Signed, error) {
	signer, err := a2acrypto.NewSigner(a2acrypto.SignerConfig{
		PrivateKey: key, KeyID: jose.Thumbprint(&key.PublicKey), Algorithm: "ES256", JWKSURL: jwksURL,
	})
	if err != nil {
		return Signed{}, fmt.Errorf("card: %w", err)
	}
	raw, err := json.Marshal(card)
	if err != nil {
		return Signed{}, fmt.Errorf("card: %w", err)
	}
	signature, err := signer.Sign(ctx, raw)
	if err != nil {
		return Signed{}, fmt.Errorf("card: %w", err)
	}
	signed := *card
	signed.Signatures = []a2a.AgentCardSignature{*signature}
	served, err := json.Marshal(signed)
	if err != nil {
		return Signed{}, fmt.Errorf("card: %w", err)
	}
	jwks, err := json.Marshal(jose.JWKS{Keys: []jose.JWK{jose.PublicJWK(&key.PublicKey)}})
	if err != nil {
		return Signed{}, fmt.Errorf("card: %w", err)
	}
	return Signed{Card: served, JWKS: jwks}, nil
}
