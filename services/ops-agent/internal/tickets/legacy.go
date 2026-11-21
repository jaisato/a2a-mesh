package tickets

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"strings"
	"time"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/propagation"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/contracts"
)

// PortLegacy is the port name of legacy-to-ai (P2) in ticket-ref.v1.
const PortLegacy = "legacy-to-ai"

// legacyPath is P2's internal support-ticket API (legacy-to-ai PR #33, SupportTicketController).
const legacyPath = "/internal/v1/support-tickets"

const (
	legacyTimeout = 10 * time.Second
	// P2 answers a four-field reference or one stored ticket: a few KiB at most.
	legacyMaxBody = 64 << 10
	// P2 refuses every request when its service token is shorter (InternalProjectionSecurity).
	legacyMinToken = 32
)

var (
	uuidPattern     = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	externalPattern = regexp.MustCompile(`^[0-9a-f]{64}$`)
	ticketIDPattern = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,64}$`)
	legacyStatuses  = map[string]string{"OPEN": "open", "ACKNOWLEDGED": "acknowledged", "CLOSED": "closed"}
)

// JTIBinder keeps the jti rule of ADR-0006 for a port whose tickets live elsewhere: BindJTI
// records the payload a jti authorised and returns ErrJTIReused for another one; ConfirmJTI marks
// it confirmed after P2 accepted it; ReleaseJTI drops an unconfirmed binding after a definite
// refusal (409/4xx) so a rejected approval cannot later impersonate another ticket; JTIBound tells,
// read-only, whether jti authorised exactly that payload for externalRef. Memory and Postgres implement it.
type JTIBinder interface {
	BindJTI(ctx context.Context, jti, externalRef, payloadSHA256 string) error
	ConfirmJTI(ctx context.Context, jti string) error
	ReleaseJTI(ctx context.Context, jti string) error
	JTIBound(ctx context.Context, jti, externalRef, payloadSHA256 string) (bool, error)
}

// Legacy opens tickets in legacy-to-ai through POST /internal/v1/support-tickets. The
// Idempotency-Key is the dedupe_key, so a retry and P2's content-only dedupe agree: the same
// content returns the same ticket (200), other content under that key or external_ref is 409.
// legacy-to-ai keeps only the approval's SHA-256, so the jti is bound locally before calling.
type Legacy struct {
	base, tenant, token string
	jtis                JTIBinder
	http                *http.Client
	logger              *slog.Logger
}

// NewLegacy checks the configuration: an http(s) base URL without query, fragment or
// credentials, the tenant's UUID and a service token of at least 32 printable characters.
func NewLegacy(baseURL, tenantID, token string, jtis JTIBinder, logger *slog.Logger) (*Legacy, error) {
	base, err := url.Parse(baseURL)
	if err != nil || (base.Scheme != "http" && base.Scheme != "https") || base.Host == "" ||
		base.RawQuery != "" || base.Fragment != "" || base.User != nil {
		return nil, errors.New("legacy-to-ai URL must be http(s) without query, fragment or credentials")
	}
	if !uuidPattern.MatchString(tenantID) {
		return nil, errors.New("legacy-to-ai tenant id must be a lowercase UUID")
	}
	if len(token) < legacyMinToken || strings.ContainsFunc(token, func(r rune) bool { return r <= ' ' || r > '~' }) {
		return nil, fmt.Errorf("legacy-to-ai service token must be at least %d printable ASCII characters", legacyMinToken)
	}
	client := &http.Client{
		Timeout: legacyTimeout,
		// A redirect means a wrong URL: never replay the bearer token elsewhere.
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	return &Legacy{base: strings.TrimSuffix(base.String(), "/"), tenant: tenantID, token: token, jtis: jtis,
		http: client, logger: logger}, nil
}

// Open implements Port.
func (l *Legacy) Open(ctx context.Context, req OpenRequest) (contracts.TicketRef, error) {
	p := req.Proposal
	if err := l.jtis.BindJTI(ctx, req.JTI, p.DedupeKey, req.PayloadSHA256); err != nil {
		return contracts.TicketRef{}, err
	}
	body, err := json.Marshal(map[string]any{
		"tenant_id": l.tenant, "external_ref": p.DedupeKey, "category": p.Category, "priority": p.Priority,
		"title": p.Title, "description": p.Description, "affected_lines": p.AffectedLines,
		"approved_by": req.Approver, "approval_ref": req.ApprovalSHA256,
	})
	if err != nil {
		return contracts.TicketRef{}, err
	}
	httpReq, err := http.NewRequestWithContext(ctx, http.MethodPost, l.base+legacyPath, bytes.NewReader(body))
	if err != nil {
		return contracts.TicketRef{}, err
	}
	httpReq.Header.Set("Content-Type", "application/json")
	httpReq.Header.Set("Idempotency-Key", p.DedupeKey)
	data, err := l.sendRaw(httpReq, ErrPortUnavailable)
	if err != nil {
		if errors.Is(err, ErrConflict) || errors.Is(err, ErrPortUnavailable) {
			_ = l.jtis.ReleaseJTI(context.WithoutCancel(ctx), req.JTI)
		}
		return contracts.TicketRef{}, err
	}
	ref, err := legacyRef(data, p.DedupeKey)
	if err != nil {
		return contracts.TicketRef{}, err
	}
	_ = l.jtis.ConfirmJTI(context.WithoutCancel(ctx), req.JTI)
	return ref, nil
}

// Redelivered implements Port: P2's ticket of proposal when the local binding says jti authorised
// exactly payloadSHA256 for proposal.DedupeKey and P2's stored ticket has the exact same content.
func (l *Legacy) Redelivered(ctx context.Context, jti, payloadSHA256 string, proposal contracts.TicketProposal) (contracts.TicketRef, error) {
	bound, err := l.jtis.JTIBound(ctx, jti, proposal.DedupeKey, payloadSHA256)
	switch {
	case err != nil:
		return contracts.TicketRef{}, err
	case !bound:
		return contracts.TicketRef{}, ErrNotFound
	}
	data, err := l.getRaw(ctx, proposal.DedupeKey)
	if err != nil {
		return contracts.TicketRef{}, err
	}
	ref, err := legacyRef(data, proposal.DedupeKey)
	if err != nil {
		return contracts.TicketRef{}, err
	}
	if !legacyContentMatches(data, proposal) {
		return contracts.TicketRef{}, ErrNotFound
	}
	return ref, nil
}

// Get implements Port with P2's lookup by tenant and external_ref.
func (l *Legacy) Get(ctx context.Context, externalRef string) (contracts.TicketRef, error) {
	data, err := l.getRaw(ctx, externalRef)
	if err != nil {
		return contracts.TicketRef{}, err
	}
	return legacyRef(data, externalRef)
}

func (l *Legacy) getRaw(ctx context.Context, externalRef string) ([]byte, error) {
	if !externalPattern.MatchString(externalRef) {
		return nil, ErrNotFound
	}
	query := url.Values{"tenant_id": {l.tenant}, "external_ref": {externalRef}}
	httpReq, err := http.NewRequestWithContext(ctx, http.MethodGet, l.base+legacyPath+"?"+query.Encode(), nil)
	if err != nil {
		return nil, err
	}
	return l.sendRaw(httpReq, ErrNotFound)
}

// sendRaw makes one call and maps P2's status: 200/201 → the raw JSON body, 404 → notFound (an
// unknown tenant for Open, no ticket for Get), 409 → ErrConflict, 5xx/429/transport errors → a
// plain error the caller may retry, anything else (401, 400, a redirect) → ErrPortUnavailable.
func (l *Legacy) sendRaw(req *http.Request, notFound error) ([]byte, error) {
	req.Header.Set("Accept", "application/json")
	req.Header.Set("Authorization", "Bearer "+l.token)
	otel.GetTextMapPropagator().Inject(req.Context(), propagation.HeaderCarrier(req.Header))
	resp, err := l.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("legacy-to-ai unreachable: %w", err)
	}
	defer func() { _ = resp.Body.Close() }()
	data, err := io.ReadAll(io.LimitReader(resp.Body, legacyMaxBody+1))
	switch {
	case err != nil:
		return nil, fmt.Errorf("legacy-to-ai answer unreadable: %w", err)
	case len(data) > legacyMaxBody:
		return nil, errors.New("legacy-to-ai answer too large")
	}
	switch code := resp.StatusCode; {
	case code == http.StatusOK || code == http.StatusCreated:
		return data, nil
	case code == http.StatusNotFound:
		if notFound == ErrPortUnavailable {
			l.logger.Error("legacy-to-ai does not know the tenant or the route", "status", code)
		}
		return nil, notFound
	case code == http.StatusConflict:
		return nil, ErrConflict
	case code >= 500 || code == http.StatusTooManyRequests:
		return nil, fmt.Errorf("legacy-to-ai answered %d", code)
	default:
		l.logger.Error("legacy-to-ai refused the request", "status", code)
		return nil, ErrPortUnavailable
	}
}

// legacyContentMatches checks that P2's stored ticket row carries the exact content of proposal.
func legacyContentMatches(data []byte, p contracts.TicketProposal) bool {
	var row struct {
		Category      string   `json:"category"`
		Priority      string   `json:"priority"`
		Title         string   `json:"title"`
		Description   string   `json:"description"`
		AffectedLines []string `json:"affected_lines"`
	}
	if json.Unmarshal(data, &row) != nil {
		return false
	}
	return row.Category == p.Category && row.Priority == p.Priority && row.Title == p.Title &&
		row.Description == p.Description && slices.Equal(row.AffectedLines, p.AffectedLines)
}

// legacyRef reads the fields of a ticket-ref.v1 from P2's answer and checks them: the reference
// must be the one asked for, the status one of P2's three and opened_at RFC 3339 in UTC.
func legacyRef(data []byte, externalRef string) (contracts.TicketRef, error) {
	var answer struct {
		TicketID    string `json:"ticket_id"`
		ExternalRef string `json:"external_ref"`
		Status      string `json:"status"`
		OpenedAt    string `json:"opened_at"`
	}
	if err := json.Unmarshal(data, &answer); err != nil {
		return contracts.TicketRef{}, errors.New("legacy-to-ai answer is not a ticket")
	}
	status, known := legacyStatuses[answer.Status]
	opened, err := time.Parse(time.RFC3339Nano, answer.OpenedAt)
	if !ticketIDPattern.MatchString(answer.TicketID) || answer.ExternalRef != externalRef || !known || err != nil ||
		!strings.HasSuffix(answer.OpenedAt, "Z") {
		return contracts.TicketRef{}, errors.New("legacy-to-ai answer is not a valid ticket reference")
	}
	return contracts.TicketRef{TicketID: answer.TicketID, ExternalRef: externalRef, Port: PortLegacy, Status: status,
		OpenedAt: opened.UTC().Format(time.RFC3339Nano)}, nil
}
