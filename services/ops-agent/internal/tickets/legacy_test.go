package tickets

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"reflect"
	"regexp"
	"strings"
	"sync"
	"testing"
	"time"
	"unicode/utf8"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"
)

// fakeP2 implements legacy-to-ai's support-ticket API as merged in its PR #33 (origin/main
// 02703fe), derived from these files of that repository:
//   - src/main/java/com/jasato/legacy/support/SupportTicketController.java: the three routes, 201
//     for a new ticket and 200 for an existing one;
//   - src/main/java/com/jasato/legacy/support/SupportTicketRequest.java: the body and its
//     constraints (@NotBlank is String.trim, so blank means only characters up to U+0020), and
//     Content, which leaves approved_by and approval_ref out of the comparison;
//   - src/main/java/com/jasato/legacy/support/SupportTickets.java: code-point lengths, unique
//     lines, 404 for an unknown tenant, INSERT ... ON CONFLICT (tenant_id, external_ref), 409 when
//     the stored content differs, the four-field reference and the full row on both GETs;
//   - src/main/java/com/jasato/legacy/domain/Idempotency.java: the key pattern, scope (tenant,
//     principal, route, key), 409 for a reused key with other content and the stored response;
//   - src/main/java/com/jasato/legacy/projection/InternalProjectionSecurity.java: the dedicated
//     bearer token (at least 32 characters, compared exactly), 401 otherwise;
//   - src/test/java/com/jasato/legacy/SupportTicketTest.java and docs/domain.md: the behaviour the
//     fake must reproduce (replay under any key, re-approval reuse, 400 {"error":"Invalid request"}).
//
// One mutex stands for P2's transaction: a rejected request leaves neither ticket nor key behind.
type fakeP2 struct {
	t       *testing.T
	mu      sync.Mutex
	token   string
	tenants map[string]bool
	tickets map[string]map[string]any // tenant/external_ref → stored row
	keys    map[string]fakeKey        // tenant/key → idempotency record
	now     func() time.Time
	posts   int
	// override, when set, answers every request instead (to test the adapter's error paths).
	override http.HandlerFunc
}

type fakeKey struct {
	hash     string
	response map[string]any
}

const (
	p2Token  = "p2-service-token-for-tests-only-0123456789"
	p2Tenant = "8f8a5f63-1e8e-3b8f-9a3e-7d2f0c1b4a55"
)

var (
	p2Key     = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,128}$`)
	p2Line    = regexp.MustCompile(`^[A-Za-z0-9_-]{1,16}$`)
	p2Enum    = map[string]map[string]bool{"category": set("infrastructure", "rolling_stock", "weather", "third_party", "staff", "other"), "priority": set("P1", "P2", "P3", "P4")}
	errFakeP2 = errors.New("invalid")
)

func set(values ...string) map[string]bool {
	out := map[string]bool{}
	for _, v := range values {
		out[v] = true
	}
	return out
}

func newFakeP2(t *testing.T) (*fakeP2, *httptest.Server) {
	f := &fakeP2{t: t, token: p2Token, tenants: map[string]bool{p2Tenant: true}, tickets: map[string]map[string]any{},
		keys: map[string]fakeKey{}, now: fixedNow}
	server := httptest.NewServer(f)
	t.Cleanup(server.Close)
	return f, server
}

func (f *fakeP2) count(*testing.T) int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.tickets)
}

func reply(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}

func (f *fakeP2) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if f.override != nil {
		f.override(w, r)
		return
	}
	if r.Header.Get("Authorization") != "Bearer "+f.token {
		w.WriteHeader(http.StatusUnauthorized)
		return
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	switch {
	case r.Method == http.MethodPost && r.URL.Path == legacyPath:
		f.posts++
		status, body := f.open(r)
		reply(w, status, body)
	case r.Method == http.MethodGet && r.URL.Path == legacyPath:
		tenant, ref := r.URL.Query().Get("tenant_id"), r.URL.Query().Get("external_ref")
		if !uuidPattern.MatchString(tenant) || !externalPattern.MatchString(ref) {
			reply(w, http.StatusBadRequest, map[string]string{"error": "Invalid request"})
			return
		}
		if row, ok := f.tickets[tenant+"/"+ref]; ok {
			reply(w, http.StatusOK, row)
			return
		}
		reply(w, http.StatusNotFound, map[string]string{"error": "Resource not found"})
	case r.Method == http.MethodGet && strings.HasPrefix(r.URL.Path, legacyPath+"/"):
		for _, row := range f.tickets {
			if row["ticket_id"] == strings.TrimPrefix(r.URL.Path, legacyPath+"/") {
				reply(w, http.StatusOK, row)
				return
			}
		}
		reply(w, http.StatusNotFound, map[string]string{"error": "Resource not found"})
	default:
		w.WriteHeader(http.StatusNotFound)
	}
}

func notBlank(value any, max int) (string, error) {
	s, ok := value.(string)
	if !ok || strings.TrimFunc(s, func(r rune) bool { return r <= ' ' }) == "" || utf8.RuneCountInString(s) > max {
		return "", errFakeP2
	}
	return s, nil
}

func (f *fakeP2) parse(r *http.Request) (map[string]any, map[string]any, error) {
	var body map[string]any
	if json.NewDecoder(r.Body).Decode(&body) != nil {
		return nil, nil, errFakeP2
	}
	tenant, _ := body["tenant_id"].(string)
	ref, _ := body["external_ref"].(string)
	approvalRef, _ := body["approval_ref"].(string)
	if !uuidPattern.MatchString(tenant) || !externalPattern.MatchString(ref) || !externalPattern.MatchString(approvalRef) {
		return nil, nil, errFakeP2
	}
	content := map[string]any{"tenant_id": tenant, "external_ref": ref}
	for field, allowed := range p2Enum {
		value, _ := body[field].(string)
		if !allowed[value] {
			return nil, nil, errFakeP2
		}
		content[field] = value
	}
	for field, max := range map[string]int{"title": 120, "description": 2000} {
		value, err := notBlank(body[field], max)
		if err != nil {
			return nil, nil, err
		}
		content[field] = value
	}
	if _, err := notBlank(body["approved_by"], 200); err != nil {
		return nil, nil, err
	}
	lines, _ := body["affected_lines"].([]any)
	seen := map[string]bool{}
	for _, line := range lines {
		s, ok := line.(string)
		if !ok || !p2Line.MatchString(s) || seen[s] {
			return nil, nil, errFakeP2
		}
		seen[s] = true
	}
	if len(lines) < 1 || len(lines) > 20 {
		return nil, nil, errFakeP2
	}
	content["affected_lines"] = lines
	return body, content, nil
}

func (f *fakeP2) open(r *http.Request) (int, any) {
	key := r.Header.Get("Idempotency-Key")
	if !p2Key.MatchString(key) {
		return http.StatusBadRequest, map[string]string{"error": "A valid Idempotency-Key is required"}
	}
	body, content, err := f.parse(r)
	if err != nil {
		return http.StatusBadRequest, map[string]string{"error": "Invalid request"}
	}
	canonical, _ := json.Marshal(content)
	hash := fmt.Sprintf("%x", sha256.Sum256(canonical))
	tenant := content["tenant_id"].(string)
	scoped := tenant + "/" + key
	if record, ok := f.keys[scoped]; ok {
		if record.hash != hash {
			return http.StatusConflict, map[string]string{"error": "Idempotency key already used for another request"}
		}
		return http.StatusOK, record.response
	}
	if !f.tenants[tenant] {
		return http.StatusNotFound, map[string]string{"error": "Resource not found"}
	}
	stored, exists := f.tickets[tenant+"/"+content["external_ref"].(string)]
	if !exists {
		opened := f.now().UTC().Truncate(time.Microsecond).Format("2006-01-02T15:04:05.000000Z")
		stored = map[string]any{"ticket_id": newUUID(f.t), "status": "OPEN", "opened_by": "support-tickets-service",
			"approved_by": body["approved_by"], "approval_ref": body["approval_ref"], "opened_at": opened,
			"updated_at": opened, "version": 1}
		for k, v := range content {
			stored[k] = v
		}
	}
	for field, value := range content {
		if !reflect.DeepEqual(stored[field], value) {
			return http.StatusConflict, map[string]string{"error": "Ticket reference already used for another request"}
		}
	}
	f.tickets[tenant+"/"+content["external_ref"].(string)] = stored
	reference := map[string]any{"ticket_id": stored["ticket_id"], "external_ref": stored["external_ref"],
		"status": stored["status"], "opened_at": stored["opened_at"]}
	f.keys[scoped] = fakeKey{hash: hash, response: reference}
	if exists {
		return http.StatusOK, reference
	}
	return http.StatusCreated, reference
}

func newUUID(t *testing.T) string {
	b := make([]byte, 16)
	if _, err := rand.Read(b); err != nil {
		t.Fatal(err)
	}
	b[6], b[8] = (b[6]&0x0f)|0x40, (b[8]&0x3f)|0x80
	h := hex.EncodeToString(b)
	return h[0:8] + "-" + h[8:12] + "-" + h[12:16] + "-" + h[16:20] + "-" + h[20:]
}

// legacyStore runs the shared Port contract against Legacy, the fake P2 counting tickets.
type legacyStore struct {
	*Legacy
	p2 *fakeP2
}

func (s legacyStore) count(t *testing.T) int { return s.p2.count(t) }

func newLegacyStore(t *testing.T, jtis JTIBinder) (legacyStore, *fakeP2) {
	t.Helper()
	p2, server := newFakeP2(t)
	port, err := NewLegacy(server.URL+"/", p2Tenant, p2Token, jtis, slog.New(slog.DiscardHandler))
	if err != nil {
		t.Fatal(err)
	}
	return legacyStore{Legacy: port, p2: p2}, p2
}

var legacyShape = portShape{name: PortLegacy, openedAt: "2026-11-21T09:30:15.123456Z",
	id: regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)}

func TestLegacyPort(t *testing.T) {
	portContract(t, legacyShape, func(t *testing.T) store {
		s, _ := newLegacyStore(t, NewMemory(fixedNow))
		return s
	})
}

func approvedForP2(t *testing.T) OpenRequest {
	req := approved(t, "infrastructure", payloadA, jti1)
	req.Approver, req.ApprovalSHA256 = "approver-subject", payloadB
	return req
}

func TestLegacySendsP2sRequestExactly(t *testing.T) {
	s, p2 := newLegacyStore(t, NewMemory(fixedNow))
	var got *http.Request
	var body map[string]any
	inner := p2.ServeHTTP
	p2.override = func(w http.ResponseWriter, r *http.Request) {
		data := new(bytes.Buffer)
		_, _ = data.ReadFrom(r.Body)
		_ = json.Unmarshal(data.Bytes(), &body)
		got = r.Clone(context.Background())
		r.Body = readCloser{bytes.NewReader(data.Bytes())}
		p2.override = nil
		inner(w, r)
	}
	req := approvedForP2(t)
	if _, err := s.Open(t.Context(), req); err != nil {
		t.Fatal(err)
	}
	p := req.Proposal
	want := map[string]any{"tenant_id": p2Tenant, "external_ref": p.DedupeKey, "category": "infrastructure",
		"priority": "P2", "title": "t", "description": "d", "affected_lines": []any{"R2N"},
		"approved_by": "approver-subject", "approval_ref": payloadB}
	if !reflect.DeepEqual(body, want) {
		t.Fatalf("body = %v, want %v", body, want)
	}
	if got.Header.Get("Idempotency-Key") != p.DedupeKey || got.Header.Get("Authorization") != "Bearer "+p2Token ||
		got.Header.Get("Content-Type") != "application/json" || got.URL.Path != legacyPath {
		t.Fatalf("request = %s %s %v", got.Method, got.URL, got.Header)
	}
}

type readCloser struct{ *bytes.Reader }

func (readCloser) Close() error { return nil }

func TestLegacyMapsP2Statuses(t *testing.T) {
	s, p2 := newLegacyStore(t, NewMemory(fixedNow))
	req := approvedForP2(t)
	first, err := s.Open(t.Context(), req)
	if err != nil {
		t.Fatal(err)
	}
	for status, want := range map[string]string{"ACKNOWLEDGED": "acknowledged", "CLOSED": "closed", "OPEN": "open"} {
		p2.tickets[p2Tenant+"/"+req.Proposal.DedupeKey]["status"] = status
		got, err := s.Get(t.Context(), req.Proposal.DedupeKey)
		if err != nil || got.Status != want || got.TicketID != first.TicketID || got.Port != PortLegacy {
			t.Fatalf("%s: %+v, %v", status, got, err)
		}
	}
	p2.tickets[p2Tenant+"/"+req.Proposal.DedupeKey]["status"] = "REOPENED"
	if _, err := s.Get(t.Context(), req.Proposal.DedupeKey); err == nil || errors.Is(err, ErrNotFound) {
		t.Fatalf("an unknown status must fail closed: %v", err)
	}
}

func TestLegacyMapsP2Errors(t *testing.T) {
	answer := func(status int, body string) http.HandlerFunc {
		return func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(status)
			_, _ = w.Write([]byte(body))
		}
	}
	valid := `{"ticket_id":"t-1","external_ref":"%s","status":"OPEN","opened_at":"2026-11-21T09:30:15Z"}`
	req := approvedForP2(t)
	for name, tc := range map[string]struct {
		handler   http.HandlerFunc
		sentinel  error // nil: a plain error, which the agent reports as retryable
		mustBeErr bool
	}{
		"unknown tenant":     {answer(404, `{"error":"Resource not found"}`), ErrPortUnavailable, true},
		"wrong token":        {answer(401, ``), ErrPortUnavailable, true},
		"invalid request":    {answer(400, `{"error":"Invalid request"}`), ErrPortUnavailable, true},
		"redirect":           {func(w http.ResponseWriter, r *http.Request) { http.Redirect(w, r, "http://elsewhere/", 307) }, ErrPortUnavailable, true},
		"conflict":           {answer(409, `{"error":"Ticket reference already used for another request"}`), ErrConflict, true},
		"server error":       {answer(500, ``), nil, true},
		"unavailable":        {answer(503, ``), nil, true},
		"rate limited":       {answer(429, ``), nil, true},
		"not json":           {answer(201, `<html>`), nil, true},
		"another reference":  {answer(201, fmt.Sprintf(valid, payloadA)), nil, true},
		"unknown status":     {answer(201, strings.Replace(fmt.Sprintf(valid, req.Proposal.DedupeKey), "OPEN", "open", 1)), nil, true},
		"bad ticket id":      {answer(201, strings.Replace(fmt.Sprintf(valid, req.Proposal.DedupeKey), "t-1", "t 1", 1)), nil, true},
		"offset timestamp":   {answer(201, strings.Replace(fmt.Sprintf(valid, req.Proposal.DedupeKey), "Z", "+01:00", 1)), nil, true},
		"no timestamp":       {answer(201, strings.Replace(fmt.Sprintf(valid, req.Proposal.DedupeKey), "2026-11-21T09:30:15Z", "", 1)), nil, true},
		"oversized answer":   {answer(201, strings.Repeat(" ", legacyMaxBody+1)), nil, true},
		"a valid reference":  {answer(201, fmt.Sprintf(valid, req.Proposal.DedupeKey)), nil, false},
		"an existing ticket": {answer(200, fmt.Sprintf(valid, req.Proposal.DedupeKey)), nil, false},
	} {
		t.Run(name, func(t *testing.T) {
			s, p2 := newLegacyStore(t, NewMemory(fixedNow))
			p2.override = tc.handler
			ref, err := s.Open(t.Context(), req)
			switch {
			case !tc.mustBeErr:
				if err != nil || ref.TicketID != "t-1" || ref.Status != "open" || ref.OpenedAt != "2026-11-21T09:30:15Z" {
					t.Fatalf("ref = %+v, %v", ref, err)
				}
			case err == nil:
				t.Fatal("want an error")
			case tc.sentinel != nil && !errors.Is(err, tc.sentinel):
				t.Fatalf("err = %v, want %v", err, tc.sentinel)
			case tc.sentinel == nil && (errors.Is(err, ErrPortUnavailable) || errors.Is(err, ErrConflict)):
				t.Fatalf("err = %v, want a retryable error", err)
			}
		})
	}
}

func TestLegacyFailsClosedWhenP2IsUnreachableOrSlow(t *testing.T) {
	s, p2 := newLegacyStore(t, NewMemory(fixedNow))
	release := make(chan struct{})
	p2.override = func(http.ResponseWriter, *http.Request) { <-release }
	defer close(release)
	ctx, cancel := context.WithTimeout(t.Context(), 50*time.Millisecond)
	defer cancel()
	if _, err := s.Open(ctx, approvedForP2(t)); err == nil || errors.Is(err, ErrPortUnavailable) {
		t.Fatalf("a timeout must be retryable: %v", err)
	}
	down, err := NewLegacy("http://127.0.0.1:1", p2Tenant, p2Token, NewMemory(fixedNow), slog.New(slog.DiscardHandler))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := down.Get(t.Context(), approvedForP2(t).Proposal.DedupeKey); err == nil || errors.Is(err, ErrNotFound) {
		t.Fatalf("a refused connection must be retryable: %v", err)
	}
}

func TestLegacyGetNeverAsksForAMalformedReference(t *testing.T) {
	s, p2 := newLegacyStore(t, NewMemory(fixedNow))
	for _, ref := range []string{"", "ABC", payloadA + "0", "../../x"} {
		if _, err := s.Get(t.Context(), ref); !errors.Is(err, ErrNotFound) {
			t.Fatalf("%q: %v", ref, err)
		}
	}
	if p2.posts != 0 {
		t.Fatal("no request expected")
	}
}

type failingJTIs struct{ err error }

func (f failingJTIs) BindJTI(context.Context, string, string, string) error { return f.err }

func (f failingJTIs) ConfirmJTI(context.Context, string) error { return f.err }

func (f failingJTIs) ReleaseJTI(context.Context, string) error { return f.err }

func (f failingJTIs) JTIBound(context.Context, string, string, string) (bool, error) {
	return false, f.err
}

func TestLegacyRedeliveredVerifiesContentAndConfirmedBindings(t *testing.T) {
	s, p2 := newLegacyStore(t, NewMemory(fixedNow))
	// 1. An attempt whose POST fails with 500 stays bound (unconfirmed), then another proposal
	// opens a ticket under the same dedupe_key: Redelivered must reject the content mismatch.
	failed := approved(t, "infrastructure", payloadB, jti2)
	failed.Proposal.Title = "different title"
	p2.override = func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusInternalServerError) }
	if _, err := s.Open(t.Context(), failed); err == nil {
		t.Fatal("500 must fail open")
	}
	p2.override = nil
	orig := approved(t, "infrastructure", payloadA, jti1)
	first, err := s.Open(t.Context(), orig)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.Redelivered(t.Context(), jti2, payloadB, failed.Proposal); !errors.Is(err, ErrNotFound) {
		t.Fatalf("content mismatch = %v, want ErrNotFound", err)
	}
	// 2. A confirmed jti survives a later transient 401 on retry and still answers Redelivered.
	p2.override = func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusUnauthorized) }
	if _, err := s.Open(t.Context(), orig); !errors.Is(err, ErrPortUnavailable) {
		t.Fatalf("401 = %v, want ErrPortUnavailable", err)
	}
	p2.override = nil
	again, err := s.Redelivered(t.Context(), jti1, payloadA, orig.Proposal)
	if err != nil || again != first {
		t.Fatalf("confirmed redelivery = %+v, %v; want %+v", again, err, first)
	}
}

func TestLegacyBindsTheJTIBeforeCallingP2(t *testing.T) {
	for _, want := range []error{ErrJTIReused, errors.New("ticket store: down")} {
		s, p2 := newLegacyStore(t, failingJTIs{want})
		if _, err := s.Open(t.Context(), approvedForP2(t)); !errors.Is(err, want) {
			t.Fatalf("err = %v, want %v", err, want)
		}
		if p2.posts != 0 {
			t.Fatal("P2 must not be called when the jti cannot be bound")
		}
	}
}

func TestNewLegacyValidatesItsConfiguration(t *testing.T) {
	jtis := NewMemory(fixedNow)
	for name, args := range map[string][3]string{
		"relative url":     {"/legacy", p2Tenant, p2Token},
		"ftp url":          {"ftp://legacy", p2Tenant, p2Token},
		"url with query":   {"http://legacy/?x=1", p2Tenant, p2Token},
		"url with user":    {"http://u:p@legacy", p2Tenant, p2Token},
		"tenant not uuid":  {"http://legacy", "tenant-a", p2Token},
		"uppercase tenant": {"http://legacy", strings.ToUpper(p2Tenant), p2Token},
		"short token":      {"http://legacy", p2Tenant, "short"},
		"token with space": {"http://legacy", p2Tenant, p2Token + " x"},
		"token newline":    {"http://legacy", p2Tenant, p2Token + "\n"},
	} {
		t.Run(name, func(t *testing.T) {
			_, err := NewLegacy(args[0], args[1], args[2], jtis, slog.New(slog.DiscardHandler))
			if err == nil || strings.Contains(err.Error(), p2Token) {
				t.Fatalf("err = %v", err)
			}
		})
	}
}

func TestLegacyNeverLogsTheToken(t *testing.T) {
	var logs bytes.Buffer
	p2, server := newFakeP2(t)
	p2.token = "another-token-the-adapter-does-not-have-0123"
	port, err := NewLegacy(server.URL, p2Tenant, p2Token, NewMemory(fixedNow), slog.New(slog.NewJSONHandler(&logs, nil)))
	if err != nil {
		t.Fatal(err)
	}
	_, err = port.Open(t.Context(), approvedForP2(t))
	if !errors.Is(err, ErrPortUnavailable) || strings.Contains(err.Error(), p2Token) ||
		strings.Contains(logs.String(), p2Token) || !strings.Contains(logs.String(), `"status":401`) {
		t.Fatalf("err = %v, logs = %s", err, logs.String())
	}
}

func TestMemoryBindJTI(t *testing.T) {
	m := NewMemory(fixedNow)
	if m.BindJTI(t.Context(), jti1, payloadA, payloadA) != nil || m.BindJTI(t.Context(), jti1, payloadA, payloadA) != nil {
		t.Fatal("binding a jti to its payload twice is a re-delivery")
	}
	if err := m.BindJTI(t.Context(), jti1, payloadA, payloadB); !errors.Is(err, ErrJTIReused) {
		t.Fatalf("err = %v", err)
	}
}

// The contract tests' fake must itself behave as P2's own tests say (SupportTicketTest).
func TestFakeP2FollowsLegacyToAIsTests(t *testing.T) {
	p2, server := newFakeP2(t)
	call := func(key string, body map[string]any) (int, map[string]any) {
		data, _ := json.Marshal(body)
		r, _ := http.NewRequest(http.MethodPost, server.URL+legacyPath, bytes.NewReader(data))
		r.Header.Set("Authorization", "Bearer "+p2Token)
		r.Header.Set("Idempotency-Key", key)
		resp, err := http.DefaultClient.Do(r)
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = resp.Body.Close() }()
		var out map[string]any
		_ = json.NewDecoder(resp.Body).Decode(&out)
		return resp.StatusCode, out
	}
	body := map[string]any{"tenant_id": p2Tenant, "external_ref": payloadA, "category": "infrastructure",
		"priority": "P2", "title": "Signal failure", "description": "Synthetic", "affected_lines": []string{"R1", "R2N"},
		"approved_by": "synthetic-approver", "approval_ref": payloadB}
	with := func(field string, value any) map[string]any {
		out := map[string]any{}
		for k, v := range body {
			out[k] = v
		}
		out[field] = value
		return out
	}
	status, opened := call("open-1", body)
	if status != 201 || len(opened) != 4 || opened["status"] != "OPEN" {
		t.Fatalf("%d %v", status, opened)
	}
	reapproved := with("approved_by", "second-approver")
	for key, b := range map[string]map[string]any{"open-1": body, "open-2": body, "open-4": reapproved} {
		if status, again := call(key, b); status != 200 || !reflect.DeepEqual(again, opened) {
			t.Fatalf("%s: %d %v", key, status, again)
		}
	}
	for _, key := range []string{"open-3", "open-1"} {
		if status, _ := call(key, with("priority", "P1")); status != 409 {
			t.Fatalf("%s: %d", key, status)
		}
	}
	if _, kept := p2.keys[p2Tenant+"/open-3"]; kept {
		t.Fatal("a refused request must leave no idempotency record")
	}
	for name, b := range map[string]map[string]any{
		"blank title": with("title", " \t"), "long title": with("title", strings.Repeat("é", 121)),
		"duplicate lines": with("affected_lines", []string{"R1", "R1"}), "no lines": with("affected_lines", []string{}),
		"long approver": with("approved_by", strings.Repeat("x", 201)), "bad approval ref": with("approval_ref", "x"),
		"bad category": with("category", "other-thing"),
	} {
		if status, _ := call("k-"+strings.ReplaceAll(name, " ", "-"), b); status != 400 {
			t.Fatalf("%s: %d", name, status)
		}
	}
	if status, _ := call("malformed key!", body); status != 400 {
		t.Fatalf("malformed key: %d", status)
	}
	if status, _ := call("open-5", with("tenant_id", "00000000-0000-4000-8000-000000000000")); status != 404 {
		t.Fatalf("unknown tenant: %d", status)
	}
	if n := p2.count(t); n != 1 {
		t.Fatalf("%d tickets", n)
	}
}

func TestLegacyPropagatesW3CTraceparent(t *testing.T) {
	prev := otel.GetTextMapPropagator()
	otel.SetTextMapPropagator(propagation.TraceContext{})
	t.Cleanup(func() { otel.SetTextMapPropagator(prev) })

	s, p2 := newLegacyStore(t, NewMemory(fixedNow))
	var gotTraceparent string
	inner := p2.ServeHTTP
	p2.override = func(w http.ResponseWriter, r *http.Request) {
		gotTraceparent = r.Header.Get("Traceparent")
		p2.override = nil
		inner(w, r)
	}

	tid, _ := trace.TraceIDFromHex("4bf92f3577b34da6a3ce929d0e0e4736")
	sid, _ := trace.SpanIDFromHex("00f067aa0ba902b7")
	ctx := trace.ContextWithSpanContext(t.Context(), trace.NewSpanContext(trace.SpanContextConfig{
		TraceID: tid, SpanID: sid, TraceFlags: trace.FlagsSampled,
	}))
	if _, err := s.Open(ctx, approvedForP2(t)); err != nil {
		t.Fatal(err)
	}
	want := "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
	if gotTraceparent != want {
		t.Fatalf("traceparent = %q, want %q", gotTraceparent, want)
	}
}
