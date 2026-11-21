package tickets

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"sync"
	"time"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/contracts"
)

// The Port errors are fixed reason codes, safe to return to the caller.
var (
	// ErrConflict: a ticket with this dedupe key exists with different content.
	ErrConflict = errors.New("ticket_conflict")
	// ErrNotFound: no ticket has this external_ref.
	ErrNotFound = errors.New("ticket_not_found")
	// ErrJTIReused: the approval's jti already authorised a different proposal.
	ErrJTIReused = errors.New("approval_jti_reused")
	// ErrPortUnavailable: the configured port cannot open tickets.
	ErrPortUnavailable = errors.New("ticket_port_unavailable")
)

// OpenRequest is an approved proposal: the proposal as received, the JCS SHA-256 the approval
// bound, the approval's jti, its subject and the SHA-256 of the token itself. legacy-to-ai keeps
// the last two as approved_by and approval_ref (never the token); the internal stores ignore them.
type OpenRequest struct {
	Proposal       contracts.TicketProposal
	PayloadSHA256  string
	JTI            string
	Approver       string
	ApprovalSHA256 string
}

// Port opens tickets (the TicketPort of the design). Open is idempotent by the proposal's
// dedupe_key and compares content only (ContentSHA256), as legacy-to-ai does: the same content,
// re-delivered, approved again or proposed by another action, returns the same ticket-ref.v1 and
// opens nothing new; other content under that dedupe key is ErrConflict. One jti binds one
// payload: re-presenting it with that payload returns the first result, with another payload it
// is ErrJTIReused. The jti is recorded atomically with the ticket. Get recovers a ticket-ref by
// its external_ref (the dedupe key) or returns ErrNotFound. Redelivered is the read-only half of
// the jti rule for an approval that has expired since it was used: the ticket of proposal when jti
// already authorised exactly payloadSHA256 and the stored ticket matches proposal's content, else
// ErrNotFound; it never opens anything.
type Port interface {
	Open(ctx context.Context, req OpenRequest) (contracts.TicketRef, error)
	Get(ctx context.Context, externalRef string) (contracts.TicketRef, error)
	Redelivered(ctx context.Context, jti, payloadSHA256 string, proposal contracts.TicketProposal) (contracts.TicketRef, error)
}

// ContentSHA256 is the JCS SHA-256 of what a ticket says (incident_id, category, priority, title,
// description, affected_lines), without the ids of the proposal and of the action behind it.
func ContentSHA256(p contracts.TicketProposal) (string, error) {
	doc, err := json.Marshal(map[string]any{
		"incident_id": p.IncidentID, "category": p.Category, "priority": p.Priority, "title": p.Title,
		"description": p.Description, "affected_lines": p.AffectedLines,
	})
	if err != nil {
		return "", err
	}
	return contracts.CanonicalSHA256(doc)
}

// PortInternal is the port name of the agent's own ticket store, in memory or in Postgres.
const PortInternal = "internal"

func newTicketID() string { return "tkt-" + rand.Text() }

// openedAt is second-precision UTC, so a ticket read back from Postgres equals the one first returned.
func openedAt(now func() time.Time) time.Time { return now().UTC().Truncate(time.Second) }

func ticketRef(id, externalRef, status string, opened time.Time) contracts.TicketRef {
	return contracts.TicketRef{TicketID: id, ExternalRef: externalRef, Port: PortInternal, Status: status,
		OpenedAt: opened.UTC().Format(time.RFC3339)}
}

// Memory is the internal store kept in process memory: tickets vanish on restart, so the agent
// only uses it with MESH_ENV=local or test.
type Memory struct {
	mu      sync.Mutex
	now     func() time.Time
	tickets map[string]memoryTicket // by external_ref (dedupe key)
	jtis    map[string]jtiBinding   // jti → external_ref and payload SHA-256 it authorised
}

type jtiBinding struct {
	externalRef   string
	payloadSHA256 string
	confirmed     bool
}

type memoryTicket struct {
	ref           contracts.TicketRef
	contentSHA256 string
	proposal      contracts.TicketProposal
}

// NewMemory returns an empty in-memory store.
func NewMemory(now func() time.Time) *Memory {
	return &Memory{now: now, tickets: map[string]memoryTicket{}, jtis: map[string]jtiBinding{}}
}

// Len is the number of tickets held.
func (m *Memory) Len() int {
	m.mu.Lock()
	defer m.mu.Unlock()
	return len(m.tickets)
}

// Open implements Port.
func (m *Memory) Open(_ context.Context, req OpenRequest) (contracts.TicketRef, error) {
	content, err := ContentSHA256(req.Proposal)
	if err != nil {
		return contracts.TicketRef{}, err
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	key := req.Proposal.DedupeKey
	existing, found := m.tickets[key]
	if found && existing.contentSHA256 != content {
		return contracts.TicketRef{}, ErrConflict
	}
	if bound, used := m.jtis[req.JTI]; used && bound.payloadSHA256 != req.PayloadSHA256 {
		return contracts.TicketRef{}, ErrJTIReused
	}
	if !found {
		existing = memoryTicket{ref: ticketRef(newTicketID(), key, "open", openedAt(m.now)), contentSHA256: content,
			proposal: req.Proposal}
		m.tickets[key] = existing
	}
	m.jtis[req.JTI] = jtiBinding{externalRef: key, payloadSHA256: req.PayloadSHA256, confirmed: true}
	return existing.ref, nil
}

// BindJTI records that jti authorised payloadSHA256 (for externalRef), or returns ErrJTIReused
// when it already authorised another payload: the jti rule for a port that keeps no tickets here.
func (m *Memory) BindJTI(_ context.Context, jti, externalRef, payloadSHA256 string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if bound, used := m.jtis[jti]; used {
		if bound.payloadSHA256 != payloadSHA256 {
			return ErrJTIReused
		}
		return nil
	}
	m.jtis[jti] = jtiBinding{externalRef: externalRef, payloadSHA256: payloadSHA256}
	return nil
}

// ConfirmJTI implements JTIBinder: marks a bound jti as confirmed by the remote ticket port.
func (m *Memory) ConfirmJTI(_ context.Context, jti string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if bound, ok := m.jtis[jti]; ok {
		bound.confirmed = true
		m.jtis[jti] = bound
	}
	return nil
}

// ReleaseJTI implements JTIBinder: drops an unconfirmed jti binding after a definite refusal.
func (m *Memory) ReleaseJTI(_ context.Context, jti string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if bound, ok := m.jtis[jti]; ok && !bound.confirmed {
		delete(m.jtis, jti)
	}
	return nil
}

// JTIBound implements JTIBinder: whether jti authorised exactly payloadSHA256 for externalRef.
func (m *Memory) JTIBound(_ context.Context, jti, externalRef, payloadSHA256 string) (bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	bound, used := m.jtis[jti]
	return used && bound.externalRef == externalRef && bound.payloadSHA256 == payloadSHA256, nil
}

// Redelivered implements Port.
func (m *Memory) Redelivered(_ context.Context, jti, payloadSHA256 string, proposal contracts.TicketProposal) (contracts.TicketRef, error) {
	content, err := ContentSHA256(proposal)
	if err != nil {
		return contracts.TicketRef{}, err
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	bound, used := m.jtis[jti]
	if !used || bound.externalRef != proposal.DedupeKey || bound.payloadSHA256 != payloadSHA256 {
		return contracts.TicketRef{}, ErrNotFound
	}
	ticket, ok := m.tickets[proposal.DedupeKey]
	if !ok || ticket.contentSHA256 != content {
		return contracts.TicketRef{}, ErrNotFound
	}
	return ticket.ref, nil
}

// Get implements Port.
func (m *Memory) Get(_ context.Context, externalRef string) (contracts.TicketRef, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	ticket, ok := m.tickets[externalRef]
	if !ok {
		return contracts.TicketRef{}, ErrNotFound
	}
	return ticket.ref, nil
}
