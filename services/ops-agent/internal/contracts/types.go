package contracts

// Timestamps stay RFC 3339 strings as sent and enums stay strings: the schema is what checks them.

// Incident is an incident.v1 payload. Description is UNTRUSTED alert text by language: data, never
// instructions.
type Incident struct {
	IncidentID  string            `json:"incident_id"`
	Source      string            `json:"source"`
	DetectedAt  string            `json:"detected_at"`
	Lines       []string          `json:"lines"`
	Stops       []string          `json:"stops,omitempty"`
	Cause       string            `json:"cause"`
	Effect      string            `json:"effect"`
	Severity    string            `json:"severity"`
	Description map[string]string `json:"description"`
}

// Diagnosis is a diagnosis.v1 payload: LLM output, never an authorisation.
type Diagnosis struct {
	IncidentID    string     `json:"incident_id"`
	Summary       string     `json:"summary"`
	ProbableCause string     `json:"probable_cause"`
	CauseDetail   string     `json:"cause_detail"`
	Confidence    float64    `json:"confidence"`
	AffectedLines []string   `json:"affected_lines"`
	Impact        Impact     `json:"impact"`
	Evidence      []Evidence `json:"evidence"`
}

// Impact is the estimated effect on service.
type Impact struct {
	EstimatedDelayMinutes int    `json:"estimated_delay_minutes"`
	ServiceLevel          string `json:"service_level"`
}

// Evidence is one tool result behind a diagnosis.
type Evidence struct {
	Tool    string `json:"tool"`
	Ref     string `json:"ref"`
	Summary string `json:"summary"`
}

// Budget is the token budget left for a delegated task.
type Budget struct {
	RemainingTokens int64 `json:"remaining_tokens"`
}

// ProposeTicketInput is the propose-ticket-input.v1 payload of the propose_ticket skill.
type ProposeTicketInput struct {
	ActionID  string    `json:"action_id"`
	Incident  Incident  `json:"incident"`
	Diagnosis Diagnosis `json:"diagnosis"`
	Budget    *Budget   `json:"budget,omitempty"`
}

// TicketProposal is a ticket-proposal.v1 payload, pending human approval.
type TicketProposal struct {
	ProposalID    string   `json:"proposal_id"`
	IncidentID    string   `json:"incident_id"`
	ActionID      string   `json:"action_id"`
	DedupeKey     string   `json:"dedupe_key"`
	Category      string   `json:"category"`
	Priority      string   `json:"priority"`
	Title         string   `json:"title"`
	Description   string   `json:"description"`
	AffectedLines []string `json:"affected_lines"`
}

// TicketRef is a ticket-ref.v1 payload; ExternalRef is the proposal's dedupe key.
type TicketRef struct {
	TicketID    string `json:"ticket_id"`
	ExternalRef string `json:"external_ref"`
	Port        string `json:"port"`
	Status      string `json:"status"`
	OpenedAt    string `json:"opened_at"`
}

// OpenTicketInput is the open-ticket-input.v1 payload of the open_ticket skill: the proposal the
// human approved and the compact JWS approval token over it.
type OpenTicketInput struct {
	ActionID string         `json:"action_id"`
	Proposal TicketProposal `json:"proposal"`
	Approval string         `json:"approval"`
}

// ApprovalClaims are the approval-claims.v1 claims of an approval token.
type ApprovalClaims struct {
	Issuer   string      `json:"iss"`
	Subject  string      `json:"sub"`
	Audience []string    `json:"aud"`
	IAT      int64       `json:"iat"`
	Exp      int64       `json:"exp"`
	JTI      string      `json:"jti"`
	Roles    []string    `json:"roles"`
	Act      ApprovalAct `json:"act"`
}

// ApprovalAct binds an approval to one incident, action, skill and exact payload.
type ApprovalAct struct {
	IncidentID    string `json:"incident_id"`
	ActionID      string `json:"action_id"`
	Skill         string `json:"skill"`
	PayloadSHA256 string `json:"payload_sha256"`
}
