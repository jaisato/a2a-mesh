package tickets

import (
	"context"
	"errors"
	"os"
	"regexp"
	"sync"
	"testing"
	"time"

	"github.com/testcontainers/testcontainers-go"
	"github.com/testcontainers/testcontainers-go/modules/postgres"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/contracts"
)

var fixedNow = func() time.Time { return time.Date(2026, 11, 21, 9, 30, 15, 123456789, time.UTC) }

// store is a Port the shared tests can also count tickets in.
type store interface {
	Port
	count(t *testing.T) int
}

func (m *Memory) count(*testing.T) int {
	m.mu.Lock()
	defer m.mu.Unlock()
	return len(m.tickets)
}

func (p *Postgres) count(t *testing.T) int {
	var n int
	if err := p.pool.QueryRow(t.Context(), "SELECT count(*) FROM tickets").Scan(&n); err != nil {
		t.Fatal(err)
	}
	return n
}

func approved(t *testing.T, category, payload, jti string) OpenRequest {
	t.Helper()
	key, err := DedupeKey("rp-20261120-0742-r2n", category)
	if err != nil {
		t.Fatal(err)
	}
	return OpenRequest{
		Proposal: contracts.TicketProposal{ProposalID: "tkp-r2n-ticket", IncidentID: "rp-20261120-0742-r2n",
			ActionID: "act-r2n-ticket", DedupeKey: key, Category: category, Priority: "P2", Title: "t",
			Description: "d", AffectedLines: []string{"R2N"}},
		PayloadSHA256: payload, JTI: jti,
	}
}

const (
	payloadA = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	payloadB = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
	jti1     = "11111111-1111-4111-8111-111111111111"
	jti2     = "22222222-2222-4222-8222-222222222222"
	jti3     = "33333333-3333-4333-8333-333333333333"
)

var ticketID = regexp.MustCompile(`^tkt-[A-Z2-7]{26}$`)

// portContract is what every internal store must do; Memory and Postgres both run it.
func portContract(t *testing.T, fresh func(t *testing.T) store) {
	t.Run("opens once and returns a valid ticket-ref", func(t *testing.T) {
		s := fresh(t)
		req := approved(t, "infrastructure", payloadA, jti1)
		ref, err := s.Open(t.Context(), req)
		if err != nil {
			t.Fatal(err)
		}
		want := contracts.TicketRef{TicketID: ref.TicketID, ExternalRef: req.Proposal.DedupeKey, Port: "internal",
			Status: "open", OpenedAt: "2026-11-21T09:30:15Z"}
		if ref != want || !ticketID.MatchString(ref.TicketID) || s.count(t) != 1 {
			t.Fatalf("ref = %+v, want %+v (tickets: %d)", ref, want, s.count(t))
		}
	})
	t.Run("a re-delivery with the same jti returns the same ticket", func(t *testing.T) {
		s := fresh(t)
		first, _ := s.Open(t.Context(), approved(t, "infrastructure", payloadA, jti1))
		again, err := s.Open(t.Context(), approved(t, "infrastructure", payloadA, jti1))
		if err != nil || again != first || s.count(t) != 1 {
			t.Fatalf("again = %+v, %v; first %+v", again, err, first)
		}
	})
	t.Run("a second approval of the same proposal returns the same ticket", func(t *testing.T) {
		s := fresh(t)
		first, _ := s.Open(t.Context(), approved(t, "infrastructure", payloadA, jti1))
		second, err := s.Open(t.Context(), approved(t, "infrastructure", payloadA, jti2))
		if err != nil || second != first || s.count(t) != 1 {
			t.Fatalf("second = %+v, %v; first %+v", second, err, first)
		}
	})
	t.Run("another proposal with the same dedupe key is a conflict", func(t *testing.T) {
		s := fresh(t)
		_, _ = s.Open(t.Context(), approved(t, "infrastructure", payloadA, jti1))
		if _, err := s.Open(t.Context(), approved(t, "infrastructure", payloadB, jti2)); !errors.Is(err, ErrConflict) {
			t.Fatalf("err = %v, want ErrConflict", err)
		}
		if s.count(t) != 1 {
			t.Fatal("a conflict must not open a ticket")
		}
	})
	t.Run("a jti that authorised another proposal is refused and opens nothing", func(t *testing.T) {
		s := fresh(t)
		_, _ = s.Open(t.Context(), approved(t, "infrastructure", payloadA, jti1))
		if _, err := s.Open(t.Context(), approved(t, "weather", payloadB, jti1)); !errors.Is(err, ErrJTIReused) {
			t.Fatalf("err = %v, want ErrJTIReused", err)
		}
		if s.count(t) != 1 {
			t.Fatal("the refused open left a ticket behind")
		}
		if _, err := s.Open(t.Context(), approved(t, "weather", payloadB, jti3)); err != nil || s.count(t) != 2 {
			t.Fatalf("a fresh approval of that proposal must open it: %v", err)
		}
	})
	t.Run("parallel deliveries of one approved action open exactly one ticket", func(t *testing.T) {
		s := fresh(t)
		const deliveries = 16
		refs := make([]contracts.TicketRef, deliveries)
		errs := make([]error, deliveries)
		var start, done sync.WaitGroup
		start.Add(1)
		for i := range deliveries {
			done.Go(func() {
				start.Wait()
				jti := jti1
				if i%2 == 1 {
					jti = jti2 // half of them carry a second approval of the same proposal
				}
				refs[i], errs[i] = s.Open(context.Background(), approved(t, "infrastructure", payloadA, jti))
			})
		}
		start.Done()
		done.Wait()
		for i := range deliveries {
			if errs[i] != nil || refs[i] != refs[0] {
				t.Fatalf("delivery %d = %+v, %v; delivery 0 = %+v", i, refs[i], errs[i], refs[0])
			}
		}
		if n := s.count(t); n != 1 {
			t.Fatalf("%d tickets, want 1", n)
		}
	})
}

func TestMemoryPort(t *testing.T) {
	portContract(t, func(*testing.T) store { return NewMemory(fixedNow) })
}

func TestLegacyPortIsAStubUntilPR11(t *testing.T) {
	var port Port = Legacy{}
	if _, err := port.Open(t.Context(), approved(t, "infrastructure", payloadA, jti1)); !errors.Is(err, ErrPortUnavailable) {
		t.Fatalf("err = %v", err)
	}
}

// postgresDSN starts one disposable Postgres (Testcontainers) for the package's tests. The image
// is POSTGRES_IMAGE of docker/versions.env, which scripts/test-go.sh passes in.
func postgresDSN(t *testing.T) string {
	t.Helper()
	image := os.Getenv("OPS_TEST_POSTGRES_IMAGE")
	if image == "" {
		t.Fatal("OPS_TEST_POSTGRES_IMAGE is not set: run the Go tests through scripts/test-go.sh")
	}
	ctx := context.Background()
	container, err := postgres.Run(ctx, image, postgres.WithDatabase("ops"), postgres.WithUsername("ops"),
		postgres.WithPassword("ops-test-only"), postgres.BasicWaitStrategies())
	testcontainers.CleanupContainer(t, container)
	if err != nil {
		t.Fatal(err)
	}
	dsn, err := container.ConnectionString(ctx, "sslmode=disable")
	if err != nil {
		t.Fatal(err)
	}
	return dsn
}

func TestPostgresPort(t *testing.T) {
	dsn := postgresDSN(t)
	portContract(t, func(t *testing.T) store {
		p, err := NewPostgres(t.Context(), dsn, fixedNow)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(p.Close)
		if _, err := p.pool.Exec(t.Context(), "TRUNCATE used_jti, tickets"); err != nil {
			t.Fatal(err)
		}
		return p
	})

	t.Run("the schema is idempotent and survives a restart", func(t *testing.T) {
		first, err := NewPostgres(t.Context(), dsn, fixedNow)
		if err != nil {
			t.Fatal(err)
		}
		ref, err := first.Open(t.Context(), approved(t, "staff", payloadA, "44444444-4444-4444-8444-444444444444"))
		first.Close()
		if err != nil {
			t.Fatal(err)
		}
		restarted, err := NewPostgres(t.Context(), dsn, func() time.Time { return fixedNow().Add(time.Hour) })
		if err != nil {
			t.Fatal(err)
		}
		defer restarted.Close()
		again, err := restarted.Open(t.Context(), approved(t, "staff", payloadA, "44444444-4444-4444-8444-444444444444"))
		if err != nil || again != ref {
			t.Fatalf("after a restart = %+v, %v; want %+v", again, err, ref)
		}
	})

	t.Run("errors fail closed and never show the DSN", func(t *testing.T) {
		if _, err := NewPostgres(t.Context(), "postgres://ops:secret-password@[::1", fixedNow); err == nil ||
			regexp.MustCompile("secret-password").MatchString(err.Error()) {
			t.Fatalf("err = %v", err)
		}
		unreachable := "postgres://ops:secret-password@127.0.0.1:1/ops?sslmode=disable&connect_timeout=1"
		if _, err := NewPostgres(t.Context(), unreachable, fixedNow); err == nil ||
			regexp.MustCompile("secret-password").MatchString(err.Error()) {
			t.Fatalf("err = %v", err)
		}
		p, err := NewPostgres(t.Context(), dsn, fixedNow)
		if err != nil {
			t.Fatal(err)
		}
		p.Close()
		if _, err := p.Open(t.Context(), approved(t, "other", payloadA, jti1)); err == nil {
			t.Fatal("a closed pool must fail the open")
		}
	})
}
