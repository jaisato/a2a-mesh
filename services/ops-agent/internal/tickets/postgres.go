package tickets

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/contracts"
)

// schema is applied at startup; ops owns its database. UNIQUE(external_ref) is what makes a second
// ticket for one dedupe key impossible, and used_jti is written in the same transaction.
const schema = `
CREATE TABLE IF NOT EXISTS tickets (
	ticket_id      text PRIMARY KEY,
	external_ref   text NOT NULL UNIQUE,
	content_sha256 text NOT NULL,
	proposal       jsonb NOT NULL,
	status         text NOT NULL,
	opened_at      timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS used_jti (
	jti            text PRIMARY KEY,
	external_ref   text NOT NULL REFERENCES tickets (external_ref),
	payload_sha256 text NOT NULL,
	used_at        timestamptz NOT NULL
);
-- The jti rule for the legacy-to-ai port, which keeps its tickets in legacy-to-ai.
CREATE TABLE IF NOT EXISTS legacy_used_jti (
	jti            text PRIMARY KEY,
	external_ref   text NOT NULL,
	payload_sha256 text NOT NULL,
	used_at        timestamptz NOT NULL,
	confirmed      boolean NOT NULL DEFAULT false
);
ALTER TABLE legacy_used_jti ADD COLUMN IF NOT EXISTS confirmed boolean NOT NULL DEFAULT false;`

// Postgres is the durable internal store.
type Postgres struct {
	pool *pgxpool.Pool
	now  func() time.Time
}

// NewPostgres connects to dsn and creates the tables if needed. Errors never include the DSN.
func NewPostgres(ctx context.Context, dsn string, now func() time.Time) (*Postgres, error) {
	pool, err := pgxpool.New(ctx, dsn)
	if err != nil {
		return nil, errors.New("ticket store: unreadable database URL")
	}
	if _, err := pool.Exec(ctx, schema); err != nil {
		pool.Close()
		return nil, fmt.Errorf("ticket store: %w", err)
	}
	return &Postgres{pool: pool, now: now}, nil
}

// Close releases the connections.
func (p *Postgres) Close() { p.pool.Close() }

// Open implements Port in one READ COMMITTED transaction: both inserts are ON CONFLICT DO NOTHING,
// so a concurrent delivery waits for the first one to commit and then reads its rows.
func (p *Postgres) Open(ctx context.Context, req OpenRequest) (contracts.TicketRef, error) {
	proposal, err := json.Marshal(req.Proposal)
	if err != nil {
		return contracts.TicketRef{}, err
	}
	content, err := ContentSHA256(req.Proposal)
	if err != nil {
		return contracts.TicketRef{}, err
	}
	tx, err := p.pool.Begin(ctx)
	if err != nil {
		return contracts.TicketRef{}, fmt.Errorf("ticket store: %w", err)
	}
	defer func() { _ = tx.Rollback(context.WithoutCancel(ctx)) }()
	key, opened := req.Proposal.DedupeKey, openedAt(p.now)
	if _, err := tx.Exec(ctx, `INSERT INTO tickets (ticket_id, external_ref, content_sha256, proposal, status, opened_at)
		VALUES ($1, $2, $3, $4, 'open', $5) ON CONFLICT (external_ref) DO NOTHING`,
		newTicketID(), key, content, proposal, opened); err != nil {
		return contracts.TicketRef{}, fmt.Errorf("ticket store: %w", err)
	}
	var id, storedContent, status string
	if err := tx.QueryRow(ctx, `SELECT ticket_id, content_sha256, status, opened_at FROM tickets WHERE external_ref = $1`, key).
		Scan(&id, &storedContent, &status, &opened); err != nil {
		return contracts.TicketRef{}, fmt.Errorf("ticket store: %w", err)
	}
	if storedContent != content {
		return contracts.TicketRef{}, ErrConflict
	}
	if _, err := tx.Exec(ctx, `INSERT INTO used_jti (jti, external_ref, payload_sha256, used_at)
		VALUES ($1, $2, $3, $4) ON CONFLICT (jti) DO NOTHING`, req.JTI, key, req.PayloadSHA256, p.now().UTC()); err != nil {
		return contracts.TicketRef{}, fmt.Errorf("ticket store: %w", err)
	}
	var bound string
	if err := tx.QueryRow(ctx, `SELECT payload_sha256 FROM used_jti WHERE jti = $1`, req.JTI).Scan(&bound); err != nil {
		return contracts.TicketRef{}, fmt.Errorf("ticket store: %w", err)
	}
	if bound != req.PayloadSHA256 {
		return contracts.TicketRef{}, ErrJTIReused // the rollback also drops a ticket inserted above
	}
	if err := tx.Commit(ctx); err != nil {
		return contracts.TicketRef{}, fmt.Errorf("ticket store: %w", err)
	}
	return ticketRef(id, key, status, opened), nil
}

// BindJTI records that jti authorised payloadSHA256 (for externalRef), or returns ErrJTIReused
// when it already authorised another payload. Two statements, so the SELECT (a new READ COMMITTED
// snapshot) sees the row of a concurrent bind that the INSERT waited for.
func (p *Postgres) BindJTI(ctx context.Context, jti, externalRef, payloadSHA256 string) error {
	if _, err := p.pool.Exec(ctx, `INSERT INTO legacy_used_jti (jti, external_ref, payload_sha256, used_at)
		VALUES ($1, $2, $3, $4) ON CONFLICT (jti) DO NOTHING`, jti, externalRef, payloadSHA256, p.now().UTC()); err != nil {
		return fmt.Errorf("ticket store: %w", err)
	}
	var bound string
	if err := p.pool.QueryRow(ctx, `SELECT payload_sha256 FROM legacy_used_jti WHERE jti = $1`, jti).Scan(&bound); err != nil {
		return fmt.Errorf("ticket store: %w", err)
	}
	if bound != payloadSHA256 {
		return ErrJTIReused
	}
	return nil
}

// ConfirmJTI implements JTIBinder: marks a legacy_used_jti row as confirmed by P2.
func (p *Postgres) ConfirmJTI(ctx context.Context, jti string) error {
	if _, err := p.pool.Exec(ctx, `UPDATE legacy_used_jti SET confirmed = true WHERE jti = $1`, jti); err != nil {
		return fmt.Errorf("ticket store: %w", err)
	}
	return nil
}

// ReleaseJTI implements JTIBinder: removes an unconfirmed legacy_used_jti row after a definite refusal.
func (p *Postgres) ReleaseJTI(ctx context.Context, jti string) error {
	if _, err := p.pool.Exec(ctx, `DELETE FROM legacy_used_jti WHERE jti = $1 AND NOT confirmed`, jti); err != nil {
		return fmt.Errorf("ticket store: %w", err)
	}
	return nil
}

// JTIBound implements JTIBinder: whether jti authorised exactly payloadSHA256 for externalRef.
func (p *Postgres) JTIBound(ctx context.Context, jti, externalRef, payloadSHA256 string) (bool, error) {
	var stored string
	err := p.pool.QueryRow(ctx, `SELECT payload_sha256 FROM legacy_used_jti WHERE jti = $1 AND external_ref = $2`,
		jti, externalRef).Scan(&stored)
	switch {
	case errors.Is(err, pgx.ErrNoRows):
		return false, nil
	case err != nil:
		return false, fmt.Errorf("ticket store: %w", err)
	}
	return stored == payloadSHA256, nil
}

// Redelivered implements Port with a single read-only join over used_jti and tickets.
func (p *Postgres) Redelivered(ctx context.Context, jti, payloadSHA256 string, proposal contracts.TicketProposal) (contracts.TicketRef, error) {
	content, err := ContentSHA256(proposal)
	if err != nil {
		return contracts.TicketRef{}, err
	}
	var id, status string
	var opened time.Time
	err = p.pool.QueryRow(ctx, `SELECT t.ticket_id, t.status, t.opened_at
		FROM used_jti u JOIN tickets t ON t.external_ref = u.external_ref
		WHERE u.jti = $1 AND u.payload_sha256 = $2 AND u.external_ref = $3 AND t.content_sha256 = $4`,
		jti, payloadSHA256, proposal.DedupeKey, content).Scan(&id, &status, &opened)
	switch {
	case errors.Is(err, pgx.ErrNoRows):
		return contracts.TicketRef{}, ErrNotFound
	case err != nil:
		return contracts.TicketRef{}, fmt.Errorf("ticket store: %w", err)
	}
	return ticketRef(id, proposal.DedupeKey, status, opened), nil
}

// Get implements Port.
func (p *Postgres) Get(ctx context.Context, externalRef string) (contracts.TicketRef, error) {
	var id, status string
	var opened time.Time
	err := p.pool.QueryRow(ctx, `SELECT ticket_id, status, opened_at FROM tickets WHERE external_ref = $1`, externalRef).
		Scan(&id, &status, &opened)
	switch {
	case errors.Is(err, pgx.ErrNoRows):
		return contracts.TicketRef{}, ErrNotFound
	case err != nil:
		return contracts.TicketRef{}, fmt.Errorf("ticket store: %w", err)
	}
	return ticketRef(id, externalRef, status, opened), nil
}
