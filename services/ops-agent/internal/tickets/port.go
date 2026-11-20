package tickets

import (
	"context"
	"crypto/rand"
	"errors"
	"sync"
	"time"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/contracts"
)

// The Port errors are fixed reason codes, safe to return to the caller.
var (
	// ErrConflict: a ticket with this dedupe key exists for a different proposal.
	ErrConflict = errors.New("ticket_conflict")
	// ErrJTIReused: the approval's jti already authorised a different proposal.
	ErrJTIReused = errors.New("approval_jti_reused")
	// ErrPortUnavailable: the configured port cannot open tickets.
	ErrPortUnavailable = errors.New("ticket_port_unavailable")
)

// OpenRequest is an approved proposal: the proposal as received, the JCS SHA-256 the approval
// bound and the approval's jti.
type OpenRequest struct {
	Proposal      contracts.TicketProposal
	PayloadSHA256 string
	JTI           string
}

// Port opens tickets (the TicketPort of the design). Open is idempotent by the proposal's
// dedupe_key: the same approved proposal, re-delivered or approved again, returns the same
// ticket-ref.v1 and opens nothing new; a different proposal with that dedupe key is ErrConflict.
// A jti authorises one proposal only: replaying it with that proposal is a re-delivery, with any
// other it is ErrJTIReused. The jti is recorded atomically with the ticket.
type Port interface {
	Open(ctx context.Context, req OpenRequest) (contracts.TicketRef, error)
}

// PortInternal is the port name of the agent's own ticket store, in memory or in Postgres.
const PortInternal = "internal"

func newTicketID() string { return "tkt-" + rand.Text() }

// openedAt is second-precision UTC, so a ticket read back from Postgres equals the one first returned.
func openedAt(now func() time.Time) time.Time { return now().UTC().Truncate(time.Second) }

func ticketRef(id, externalRef string, opened time.Time) contracts.TicketRef {
	return contracts.TicketRef{TicketID: id, ExternalRef: externalRef, Port: PortInternal, Status: "open",
		OpenedAt: opened.UTC().Format(time.RFC3339)}
}

// Memory is the internal store kept in process memory: tickets vanish on restart, so the agent
// only uses it with MESH_ENV=local or test.
type Memory struct {
	mu      sync.Mutex
	now     func() time.Time
	tickets map[string]memoryTicket // by external_ref (dedupe key)
	jtis    map[string]string       // jti → payload SHA-256 it authorised
}

type memoryTicket struct {
	ref           contracts.TicketRef
	payloadSHA256 string
	proposal      contracts.TicketProposal
}

// NewMemory returns an empty in-memory store.
func NewMemory(now func() time.Time) *Memory {
	return &Memory{now: now, tickets: map[string]memoryTicket{}, jtis: map[string]string{}}
}

// Len is the number of tickets held.
func (m *Memory) Len() int {
	m.mu.Lock()
	defer m.mu.Unlock()
	return len(m.tickets)
}

// Open implements Port.
func (m *Memory) Open(_ context.Context, req OpenRequest) (contracts.TicketRef, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	key := req.Proposal.DedupeKey
	existing, found := m.tickets[key]
	if found && existing.payloadSHA256 != req.PayloadSHA256 {
		return contracts.TicketRef{}, ErrConflict
	}
	if bound, used := m.jtis[req.JTI]; used && bound != req.PayloadSHA256 {
		return contracts.TicketRef{}, ErrJTIReused
	}
	if !found {
		existing = memoryTicket{ref: ticketRef(newTicketID(), key, openedAt(m.now)), payloadSHA256: req.PayloadSHA256,
			proposal: req.Proposal}
		m.tickets[key] = existing
	}
	m.jtis[req.JTI] = req.PayloadSHA256
	return existing.ref, nil
}

// Legacy is the seam of the legacy-to-ai port (P2's POST /internal/v1/support-tickets with
// Idempotency-Key = dedupe_key). The real adapter arrives in PR 11; until then it opens nothing.
type Legacy struct{}

// Open implements Port.
func (Legacy) Open(context.Context, OpenRequest) (contracts.TicketRef, error) {
	return contracts.TicketRef{}, ErrPortUnavailable
}
