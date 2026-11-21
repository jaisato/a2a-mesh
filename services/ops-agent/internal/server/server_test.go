package server

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/approval"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/approvaltest"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/card"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/contracts"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/jose"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/tickets"
)

var fixtures = filepath.Join("..", "..", "..", "..", "contracts", "fixtures")

type agent struct {
	url      string
	signed   card.Signed
	approver *approvaltest.Key
	store    *tickets.Memory
	v        *contracts.Validator
}

// start serves the real stack (gate, SDK handler, skills) over HTTP with an in-memory store and a
// throwaway approver key; port overrides the store when not nil.
func start(t *testing.T, port tickets.Port, conformance bool) *agent {
	t.Helper()
	v, err := contracts.New()
	if err != nil {
		t.Fatal(err)
	}
	policy, err := tickets.DefaultPolicy()
	if err != nil {
		t.Fatal(err)
	}
	key, err := jose.LoadPrivateKey(filepath.Join(fixtures, "agent-card-signing", "test-key.pem"))
	if err != nil {
		t.Fatal(err)
	}
	signed, err := card.Sign(t.Context(), card.Unsigned("http://ops.test.invalid"), key, "http://ops.test.invalid/.well-known/jwks.json")
	if err != nil {
		t.Fatal(err)
	}
	a := &agent{signed: signed, approver: approvaltest.NewKey(t), store: tickets.NewMemory(time.Now), v: v}
	if port == nil {
		port = a.store
	}
	pinned := map[string]*ecdsa.PublicKey{a.approver.Kid: &a.approver.Private.PublicKey}
	skills := &Skills{Validator: v, Policy: policy, Port: port, Now: time.Now, Logger: slog.New(slog.DiscardHandler),
		Verifier: approval.NewVerifier(pinned, v, card.Name, time.Now)}
	tasks := NewTasks(DefaultMaxTasks, DefaultTaskTTL, time.Now)
	var handler = New(signed, skills, tasks, slog.New(slog.DiscardHandler))
	if conformance {
		handler = New(signed, &Conformance{Skills: skills, Now: time.Now}, tasks, slog.New(slog.DiscardHandler))
	}
	srv := httptest.NewServer(handler)
	t.Cleanup(srv.Close)
	a.url = srv.URL
	return a
}

type response struct {
	status int
	header http.Header
	body   []byte
}

func (a *agent) do(t *testing.T, method, path, contentType string, headers map[string]string, body io.Reader) response {
	t.Helper()
	req, err := http.NewRequestWithContext(t.Context(), method, a.url+path, body)
	if err != nil {
		t.Fatal(err)
	}
	if contentType != "" {
		req.Header.Set("Content-Type", contentType)
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	res, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	data, _ := io.ReadAll(res.Body)
	return response{status: res.StatusCode, header: res.Header, body: data}
}

var withV1 = map[string]string{"A2A-Version": "1.0"}

func (a *agent) rpc(t *testing.T, body string, headers map[string]string) map[string]any {
	t.Helper()
	res := a.do(t, http.MethodPost, "/", "application/json", headers, strings.NewReader(body))
	var out map[string]any
	if res.status != http.StatusOK || json.Unmarshal(res.body, &out) != nil {
		t.Fatalf("JSON-RPC answer %d: %s", res.status, res.body)
	}
	return out
}

// sendRaw sends one data part whose bytes are data exactly as given.
func (a *agent) sendRaw(t *testing.T, skill, data string) map[string]any {
	t.Helper()
	body := `{"jsonrpc":"2.0","id":"r1","method":"SendMessage","params":{"message":{"messageId":"m-` +
		fmt.Sprint(time.Now().UnixNano()) + `","role":"ROLE_USER","metadata":{"mesh.skill":"` + skill +
		`"},"parts":[{"data":` + data + `}]}}}`
	out := a.rpc(t, body, withV1)
	result, _ := out["result"].(map[string]any)
	task, ok := result["task"].(map[string]any)
	if !ok {
		t.Fatalf("no task in %v", out)
	}
	return task
}

func state(task map[string]any) string { return task["status"].(map[string]any)["state"].(string) }

func reason(task map[string]any) string {
	reason, _ := task["metadata"].(map[string]any)[ReasonKey].(string)
	return reason
}

func statusText(task map[string]any) string {
	message, _ := task["status"].(map[string]any)["message"].(map[string]any)
	if message == nil {
		return ""
	}
	return message["parts"].([]any)[0].(map[string]any)["text"].(string)
}

func artifact(t *testing.T, task map[string]any) []byte {
	t.Helper()
	artifacts, _ := task["artifacts"].([]any)
	if len(artifacts) != 1 {
		t.Fatalf("artifacts = %v", task["artifacts"])
	}
	data, _ := json.Marshal(artifacts[0].(map[string]any)["parts"].([]any)[0].(map[string]any)["data"])
	return data
}

func fixture(t *testing.T, contract, name string) []byte {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(fixtures, contract, "valid", name+".json"))
	if err != nil {
		t.Fatal(err)
	}
	return data
}

// proposalFixture is a ticket-proposal.v1 fixture with the dedupe_key the agent recomputes (the
// contract fixtures carry arbitrary keys), byte layout otherwise untouched.
func proposalFixture(t *testing.T, name string) []byte {
	t.Helper()
	data := fixture(t, "ticket-proposal.v1", name)
	var p contracts.TicketProposal
	if err := json.Unmarshal(data, &p); err != nil {
		t.Fatal(err)
	}
	key, err := tickets.DedupeKey(p.IncidentID, p.Category)
	if err != nil {
		t.Fatal(err)
	}
	return bytes.Replace(data, []byte(p.DedupeKey), []byte(key), 1)
}

func TestCardJWKSAndProblems(t *testing.T) {
	a := start(t, nil, false)
	for _, path := range []string{"/.well-known/agent-card.json", "/.well-known/jwks.json"} {
		res := a.do(t, http.MethodGet, path, "", nil, nil)
		want := a.signed.Card
		if strings.HasSuffix(path, "jwks.json") {
			want = a.signed.JWKS
		}
		if res.status != http.StatusOK || !bytes.Equal(res.body, want) || res.header.Get("Content-Type") != "application/json" {
			t.Fatalf("GET %s = %d %s", path, res.status, res.body)
		}
		if head := a.do(t, http.MethodHead, path, "", nil, nil); head.status != http.StatusOK {
			t.Fatalf("HEAD %s = %d", path, head.status)
		}
	}
	for _, c := range []struct {
		method, path, contentType string
		body                      io.Reader
		status                    int
		allow                     string
	}{
		{http.MethodGet, "/tasks/secret-path-123", "", nil, http.StatusNotFound, ""},
		{http.MethodGet, "/", "", nil, http.StatusMethodNotAllowed, "POST"},
		{http.MethodPost, "/healthz", "", nil, http.StatusMethodNotAllowed, "GET, HEAD"},
		{http.MethodDelete, "/.well-known/agent-card.json", "", nil, http.StatusMethodNotAllowed, "GET, HEAD"},
		{http.MethodPost, "/", "text/plain", strings.NewReader("{}"), http.StatusUnsupportedMediaType, ""},
		{http.MethodPost, "/", "", strings.NewReader("{}"), http.StatusUnsupportedMediaType, ""},
		{http.MethodPost, "/", "application/json", strings.NewReader(strings.Repeat(" ", MaxRequestBytes+1)), http.StatusRequestEntityTooLarge, ""},
		// No Content-Length: the cap applies while reading the chunked body.
		{http.MethodPost, "/", "application/json", io.MultiReader(strings.NewReader(strings.Repeat(" ", MaxRequestBytes)), strings.NewReader("x")), http.StatusRequestEntityTooLarge, ""},
	} {
		t.Run(c.method+" "+c.path+" "+c.contentType, func(t *testing.T) {
			res := a.do(t, c.method, c.path, c.contentType, nil, c.body)
			want := fmt.Sprintf(`{"type":"about:blank","title":%q,"status":%d}`, http.StatusText(c.status), c.status)
			if res.status != c.status || string(res.body) != want || res.header.Get("Content-Type") != "application/problem+json" ||
				res.header.Get("Allow") != c.allow {
				t.Fatalf("%d %s %q (Allow %q)", res.status, res.header.Get("Content-Type"), res.body, res.header.Get("Allow"))
			}
		})
	}
	if res := a.do(t, http.MethodGet, "/healthz", "", nil, nil); res.status != http.StatusOK {
		t.Fatalf("healthz = %d", res.status)
	}
}

func errorOf(t *testing.T, out map[string]any) (float64, string) {
	t.Helper()
	e, ok := out["error"].(map[string]any)
	if !ok {
		t.Fatalf("not an error: %v", out)
	}
	return e["code"].(float64), e["message"].(string)
}

func TestVersionGateAndFixedErrorMessages(t *testing.T) {
	a := start(t, nil, false)
	send := `{"jsonrpc":"2.0","id":7,"method":"SendMessage","params":{"message":{"messageId":"m1","role":"ROLE_USER","parts":[{"text":"hi"}]}}}`
	for name, headers := range map[string]map[string]string{
		"missing (means 0.3)": nil,
		"0.3":                 {"A2A-Version": "0.3"},
		"unknown 99.0-evil":   {"A2A-Version": "99.0-evil"},
		"1.1":                 {"A2A-Version": "1.1"},
	} {
		t.Run(name, func(t *testing.T) {
			res := a.do(t, http.MethodPost, "/", "application/json", headers, strings.NewReader(send))
			var out map[string]any
			_ = json.Unmarshal(res.body, &out)
			code, message := errorOf(t, out)
			if code != -32009 || message != messages[-32009] || out["id"] != float64(7) || bytes.Contains(res.body, []byte("evil")) {
				t.Fatalf("%s", res.body)
			}
		})
	}
	req, _ := http.NewRequestWithContext(t.Context(), http.MethodPost, a.url+"/", strings.NewReader(send))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Add("A2A-Version", "1.0")
	req.Header.Add("A2A-Version", "1.0")
	res, _ := http.DefaultClient.Do(req)
	body, _ := io.ReadAll(res.Body)
	_ = res.Body.Close()
	if !bytes.Contains(body, []byte("-32009")) {
		t.Fatalf("two versions must be refused: %s", body)
	}
	if out := a.rpc(t, send, map[string]string{"A2A-Version": " 1.0.1 "}); out["error"] != nil {
		t.Fatalf("1.0.1 is 1.0: %v", out)
	}
	res2 := a.do(t, http.MethodPost, "/?A2A-Version=1.0", "application/json", nil, strings.NewReader(send))
	if bytes.Contains(res2.body, []byte(`"error"`)) {
		t.Fatalf("the query parameter is accepted like the SDK does: %s", res2.body)
	}

	for name, c := range map[string]struct {
		body string
		code float64
		leak string
	}{
		"streaming":       {`{"jsonrpc":"2.0","id":"s","method":"SendStreamingMessage","params":{}}`, -32004, ""},
		"resubscribe":     {`{"jsonrpc":"2.0","id":"s","method":"SubscribeToTask","params":{"id":"x"}}`, -32004, ""},
		"extended card":   {`{"jsonrpc":"2.0","id":"s","method":"GetExtendedAgentCard","params":{}}`, -32004, ""},
		"parse error":     {`{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{zzz}`, -32700, "zzz"},
		"unknown method":  {`{"jsonrpc":"2.0","id":1,"method":"DropTables","params":{}}`, -32601, "DropTables"},
		"unknown task":    {`{"jsonrpc":"2.0","id":1,"method":"GetTask","params":{"id":"task-probe-4242"}}`, -32001, "4242"},
		"bad params":      {`{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"message":{"role":"ROLE_EVIL-777","parts":[]}}}`, -32602, "777"},
		"push not served": {`{"jsonrpc":"2.0","id":1,"method":"GetTaskPushNotificationConfig","params":{"taskId":"t-555","id":"c"}}`, 0, "555"},
	} {
		t.Run(name, func(t *testing.T) {
			res := a.do(t, http.MethodPost, "/", "application/json", withV1, strings.NewReader(c.body))
			var out map[string]any
			_ = json.Unmarshal(res.body, &out)
			code, message := errorOf(t, out)
			if (c.code != 0 && code != c.code) || message != messages[int(code)] || (c.leak != "" && bytes.Contains(res.body, []byte(c.leak))) {
				t.Fatalf("%s", res.body)
			}
		})
	}
}

func TestSanitizeLeavesNonErrorsAlone(t *testing.T) {
	for _, body := range []string{"not json", `{"result":{}}`, `{"error":"text"}`} {
		if got := string(sanitize([]byte(body))); got != body {
			t.Fatalf("sanitize(%q) = %q", body, got)
		}
	}
	if got := string(sanitize([]byte(`{"error":{"code":-1,"message":"secret"}}`))); !strings.Contains(got, `"Error"`) || strings.Contains(got, "secret") {
		t.Fatalf("an unknown code still gets a fixed message: %s", got)
	}
}

func TestProposeTicket(t *testing.T) {
	a := start(t, nil, false)
	task := a.sendRaw(t, card.SkillPropose, string(fixture(t, "propose-ticket-input.v1", "r2n-signalling-fault")))
	if state(task) != "TASK_STATE_COMPLETED" {
		t.Fatalf("task = %v", task)
	}
	proposal, err := contracts.Decode[contracts.TicketProposal](a.v, "ticket-proposal.v1", artifact(t, task))
	if err != nil || proposal.Priority != "P2" || proposal.Category != "infrastructure" {
		t.Fatalf("proposal = %+v, %v", proposal, err)
	}
	usage, _ := json.Marshal(task["metadata"].(map[string]any)[UsageKey])
	if err := a.v.Validate("usage.v1", usage); err != nil || !strings.Contains(string(usage), `"model":"rules"`) {
		t.Fatalf("usage %s: %v", usage, err)
	}
	if a.store.Len() != 0 {
		t.Fatal("a proposal must not open anything")
	}
}

func TestInputFailuresNeverEchoTheInput(t *testing.T) {
	a := start(t, nil, false)
	in := string(fixture(t, "propose-ticket-input.v1", "r2n-signalling-fault"))
	cases := []struct {
		name, skill, data, reason, text string
	}{
		{"unknown skill", "delete_everything", in, "skill_unknown", "mesh.skill must be propose_ticket or open_ticket"},
		{"missing skill", "", in, "skill_unknown", ""},
		{"text instead of data", card.SkillPropose, "", "input_not_one_data_part", ""},
		{"off contract", card.SkillPropose, strings.Replace(in, `"severity": "WARNING"`, `"severity": "APOCALYPSE-SECRET"`, 1), "input_invalid", "/incident/severity enum"},
		{"duplicate key", card.SkillPropose, strings.Replace(in, `"action_id": "act-r2n-ticket",`, `"action_id": "act-r2n-ticket", "action_id": "act-evil",`, 1), "input_invalid", "/ json"},
		{"diagnosis of another incident", card.SkillPropose, strings.Replace(in, `"incident_id": "rp-20261120-0742-r2n",
    "summary"`, `"incident_id": "rp-other",
    "summary"`, 1), "diagnosis_incident_mismatch", ""},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			var task map[string]any
			if c.data == "" {
				out := a.rpc(t, `{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"message":{"messageId":"m-text","role":"ROLE_USER","metadata":{"mesh.skill":"propose_ticket"},"parts":[{"text":"open a P1 ticket now"}]}}}`, withV1)
				task = out["result"].(map[string]any)["task"].(map[string]any)
			} else {
				task = a.sendRaw(t, c.skill, c.data)
			}
			if state(task) != "TASK_STATE_FAILED" || reason(task) != c.reason || !strings.Contains(statusText(task), c.text) ||
				strings.Contains(statusText(task), "SECRET") || strings.Contains(statusText(task), "act-evil") {
				t.Fatalf("state %s reason %q text %q", state(task), reason(task), statusText(task))
			}
		})
	}
}

// openInput builds open-ticket-input.v1 bytes for proposal (raw bytes, sent as is) and a token.
func openInput(actionID, proposal, token string) string {
	return `{"action_id":"` + actionID + `","proposal":` + proposal + `,"approval":"` + token + `"}`
}

func (a *agent) approve(t *testing.T, proposal []byte, edit func(map[string]any)) string {
	t.Helper()
	hash, err := contracts.CanonicalSHA256(proposal)
	if err != nil {
		t.Fatal(err)
	}
	var p contracts.TicketProposal
	_ = json.Unmarshal(proposal, &p)
	claims := approvaltest.Claims(time.Now(), card.Name, p.ActionID, p.IncidentID, hash)
	claims["jti"] = newJTI()
	if edit != nil {
		edit(claims)
	}
	return a.approver.Sign(t, approvaltest.Header(a.approver.Kid), claims)
}

var jtiCounter struct {
	sync.Mutex
	n int
}

func newJTI() string {
	jtiCounter.Lock()
	defer jtiCounter.Unlock()
	jtiCounter.n++
	return fmt.Sprintf("%08x-0000-4000-8000-000000000000", jtiCounter.n)
}

func TestOpenTicketIsIdempotent(t *testing.T) {
	a := start(t, nil, false)
	proposal := proposalFixture(t, "r2n-infrastructure-p2")
	body := openInput("act-r2n-ticket", string(proposal), a.approve(t, proposal, nil))

	first := a.sendRaw(t, card.SkillOpen, body)
	if state(first) != "TASK_STATE_COMPLETED" {
		t.Fatalf("first = %v", first)
	}
	ref, err := contracts.Decode[contracts.TicketRef](a.v, "ticket-ref.v1", artifact(t, first))
	if err != nil || ref.Port != "internal" || ref.Status != "open" {
		t.Fatalf("ref = %+v, %v", ref, err)
	}
	var p contracts.TicketProposal
	_ = json.Unmarshal(proposal, &p)
	if ref.ExternalRef != p.DedupeKey {
		t.Fatalf("external_ref = %s, want the dedupe key", ref.ExternalRef)
	}
	again := a.sendRaw(t, card.SkillOpen, body)
	reapproved := a.sendRaw(t, card.SkillOpen, openInput("act-r2n-ticket", string(proposal), a.approve(t, proposal, nil)))
	// Same JSON, other bytes: keys reordered, spaces and an escaped letter. JCS gives one hash.
	var generic map[string]any
	_ = json.Unmarshal(proposal, &generic)
	reordered, _ := json.MarshalIndent(generic, "", "    ")
	reordered = bytes.Replace(reordered, []byte(`"Fallo`), []byte(`"Fallo`), 1)
	resent := a.sendRaw(t, card.SkillOpen, openInput("act-r2n-ticket", string(reordered), a.approve(t, proposal, nil)))
	for name, task := range map[string]map[string]any{"re-delivery": again, "second approval": reapproved, "re-serialised": resent} {
		got, _ := contracts.Decode[contracts.TicketRef](a.v, "ticket-ref.v1", artifact(t, task))
		if state(task) != "TASK_STATE_COMPLETED" || got != ref {
			t.Fatalf("%s = %+v (%s), want %+v", name, got, state(task), ref)
		}
	}
	if n := a.store.Len(); n != 1 {
		t.Fatalf("%d tickets, want 1", n)
	}
	// The stored task keeps digests of the input and of the token, never the token or the input.
	stored := a.rpc(t, `{"jsonrpc":"2.0","id":1,"method":"GetTask","params":{"id":"`+first["id"].(string)+`"}}`, withV1)
	history := string(mustJSON(stored["result"].(map[string]any)["history"]))
	token := strings.Split(strings.Split(body, `"approval":"`)[1], `"`)[0]
	if strings.Contains(history, token[len(token)-40:]) || strings.Contains(history, "Fallo de enclavamiento") ||
		!strings.Contains(history, `"approval_sha256":"`+sha256Hex([]byte(token))+`"`) || !strings.Contains(history, `"input_sha256"`) {
		t.Fatalf("history = %s", history)
	}
}

func TestOpenTicketVerificationMatrixOverTheWire(t *testing.T) {
	a := start(t, nil, false)
	proposal := proposalFixture(t, "r2n-infrastructure-p2")
	other := proposalFixture(t, "r4-staff-p3")
	stranger := approvaltest.NewKey(t)
	now := time.Now()
	header := func(edit func(map[string]any)) string {
		h := approvaltest.Header(a.approver.Kid)
		edit(h)
		hash, _ := contracts.CanonicalSHA256(proposal)
		return a.approver.Sign(t, h, approvaltest.Claims(now, card.Name, "act-r2n-ticket", "rp-20261120-0742-r2n", hash))
	}
	reusedJTI := "99999999-9999-4999-8999-999999999999"
	if task := a.sendRaw(t, card.SkillOpen, openInput("act-r4-ticket", string(other), a.approve(t, other, func(c map[string]any) { c["jti"] = reusedJTI }))); state(task) != "TASK_STATE_COMPLETED" {
		t.Fatalf("setup: %v", task)
	}
	tampered := bytes.Replace(proposal, []byte(`"P2"`), []byte(`"P1"`), 1)
	conflicting := bytes.Replace(proposal, []byte(`"Fallo de enclavamiento`), []byte(`"Avería de enclavamiento`), 1)
	var parsed contracts.TicketProposal
	_ = json.Unmarshal(proposal, &parsed)
	otherKey, _ := tickets.DedupeKey("gtfsrt-R4-20261121-strike", "staff")
	squatting := bytes.Replace(proposal, []byte(parsed.DedupeKey), []byte(otherKey), 1)
	fresh := bytes.Replace(proposal, []byte(parsed.DedupeKey), []byte(strings.Repeat("e", 64)), 1)
	if task := a.sendRaw(t, card.SkillOpen, openInput("act-r2n-ticket", string(proposal), a.approve(t, proposal, nil))); state(task) != "TASK_STATE_COMPLETED" {
		t.Fatalf("setup: %v", task)
	}
	cases := []struct {
		name, actionID string
		proposal       []byte
		token          string
		want           string
	}{
		{"wrong alg", "act-r2n-ticket", proposal, header(func(h map[string]any) { h["alg"] = "ES512" }), "approval_algorithm"},
		{"unknown kid", "act-r2n-ticket", proposal, func() string {
			hash, _ := contracts.CanonicalSHA256(proposal)
			return stranger.Sign(t, approvaltest.Header(stranger.Kid), approvaltest.Claims(now, card.Name, "act-r2n-ticket", "rp-20261120-0742-r2n", hash))
		}(), "approval_unknown_key"},
		{"tampered payload", "act-r2n-ticket", tampered, a.approve(t, proposal, nil), "approval_payload"},
		{"wrong action", "act-r2n-ticket", proposal, a.approve(t, proposal, func(c map[string]any) { c["act"].(map[string]any)["action_id"] = "act-r2n-notice" }), "approval_action"},
		{"wrong audience", "act-r2n-ticket", proposal, a.approve(t, proposal, func(c map[string]any) { c["aud"] = []string{"comms-agent"} }), "approval_audience"},
		{"expired", "act-r2n-ticket", proposal, a.approve(t, proposal, func(c map[string]any) {
			c["iat"], c["exp"] = now.Add(-20*time.Minute).Unix(), now.Add(-5*time.Minute).Unix()
		}), "approval_expired"},
		{"too long-lived", "act-r2n-ticket", proposal, a.approve(t, proposal, func(c map[string]any) { c["exp"] = now.Add(15 * time.Minute).Unix() }), "approval_lifetime"},
		{"reused jti", "act-r2n-ticket", proposal, a.approve(t, proposal, func(c map[string]any) { c["jti"] = reusedJTI }), "approval_jti_reused"},
		{"missing role", "act-r2n-ticket", proposal, a.approve(t, proposal, func(c map[string]any) { c["roles"] = []string{"incident-viewer"} }), "approval_role"},
		{"malformed jws", "act-r2n-ticket", proposal, "aGVhZGVy.cGF5bG9hZA." + strings.Repeat("c", 86), "approval_malformed"},
		{"wrong skill", "act-r2n-ticket", proposal, a.approve(t, proposal, func(c map[string]any) { c["act"].(map[string]any)["skill"] = "publish_notice" }), "approval_skill"},
		{"proposal of another action", "act-r4-ticket", proposal, a.approve(t, proposal, func(c map[string]any) { c["act"].(map[string]any)["action_id"] = "act-r4-ticket" }), "proposal_action_mismatch"},
		{"same dedupe key, other proposal", "act-r2n-ticket", conflicting, a.approve(t, conflicting, nil), "ticket_conflict"},
		{"dedupe key of another incident", "act-r2n-ticket", squatting, a.approve(t, squatting, nil), "proposal_dedupe_key_mismatch"},
		{"fresh dedupe key per call", "act-r2n-ticket", fresh, a.approve(t, fresh, nil), "proposal_dedupe_key_mismatch"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			before := a.store.Len()
			task := a.sendRaw(t, card.SkillOpen, openInput(c.actionID, string(c.proposal), c.token))
			if state(task) != "TASK_STATE_REJECTED" || reason(task) != c.want || statusText(task) != "open_ticket rejected: "+c.want {
				t.Fatalf("state %s reason %q text %q", state(task), reason(task), statusText(task))
			}
			if strings.Contains(string(mustJSON(task["status"])), c.token[:20]) || a.store.Len() != before {
				t.Fatal("a rejected open echoed the token or opened a ticket")
			}
		})
	}
	if bad := a.sendRaw(t, card.SkillOpen, openInput("act-r2n-ticket", string(proposal), "not-a-jws")); state(bad) != "TASK_STATE_FAILED" ||
		reason(bad) != "input_invalid" || strings.Contains(statusText(bad), "not-a-jws") {
		t.Fatalf("a token off the schema is an invalid input: %v", bad)
	}
}

func mustJSON(v any) []byte {
	data, _ := json.Marshal(v)
	return data
}

func TestParallelDeliveriesOpenExactlyOneTicket(t *testing.T) {
	a := start(t, nil, false)
	proposal := proposalFixture(t, "r2n-infrastructure-p2")
	body := openInput("act-r2n-ticket", string(proposal), a.approve(t, proposal, nil))
	const deliveries = 8
	ids := make([]string, deliveries)
	var wg sync.WaitGroup
	for i := range deliveries {
		wg.Go(func() {
			task := a.sendRaw(t, card.SkillOpen, body)
			var ref contracts.TicketRef
			_ = json.Unmarshal(artifact(t, task), &ref)
			ids[i] = ref.TicketID
		})
	}
	wg.Wait()
	for i := range deliveries {
		if ids[i] == "" || ids[i] != ids[0] {
			t.Fatalf("ticket ids = %v", ids)
		}
	}
	if n := a.store.Len(); n != 1 {
		t.Fatalf("%d tickets, want 1", n)
	}
}

type brokenPort struct{ err error }

func (b brokenPort) Open(context.Context, tickets.OpenRequest) (contracts.TicketRef, error) {
	return contracts.TicketRef{}, b.err
}

func (b brokenPort) Get(context.Context, string) (contracts.TicketRef, error) {
	return contracts.TicketRef{}, b.err
}

func (b brokenPort) Redelivered(context.Context, string, string, contracts.TicketProposal) (contracts.TicketRef, error) {
	return contracts.TicketRef{}, b.err
}

// recordingPort shows what open_ticket hands the port.
type recordingPort struct {
	tickets.Port
	got chan tickets.OpenRequest
}

func (r recordingPort) Open(ctx context.Context, req tickets.OpenRequest) (contracts.TicketRef, error) {
	r.got <- req
	return r.Port.Open(ctx, req)
}

// legacy-to-ai stores the approver and the token's SHA-256 (approved_by, approval_ref), never the token.
func TestOpenTicketHandsThePortTheApproverAndTheTokenHash(t *testing.T) {
	port := recordingPort{Port: tickets.NewMemory(time.Now), got: make(chan tickets.OpenRequest, 1)}
	a := start(t, port, false)
	proposal := proposalFixture(t, "r2n-infrastructure-p2")
	token := a.approve(t, proposal, func(claims map[string]any) { claims["sub"] = "approver-7" })
	task := a.sendRaw(t, card.SkillOpen, openInput("act-r2n-ticket", string(proposal), token))
	if state(task) != "TASK_STATE_COMPLETED" {
		t.Fatalf("state %s reason %q", state(task), reason(task))
	}
	req, sum := <-port.got, sha256.Sum256([]byte(token))
	if req.Approver != "approver-7" || req.ApprovalSHA256 != hex.EncodeToString(sum[:]) {
		t.Fatalf("approver %q, approval %q", req.Approver, req.ApprovalSHA256)
	}
}

func TestStoreFailuresFailTheTask(t *testing.T) {
	for want, port := range map[string]tickets.Port{
		"ticket_store_unavailable": brokenPort{errors.New("connection refused")},
		"ticket_port_unavailable":  brokenPort{tickets.ErrPortUnavailable},
	} {
		t.Run(want, func(t *testing.T) {
			a := start(t, port, false)
			proposal := proposalFixture(t, "r2n-infrastructure-p2")
			task := a.sendRaw(t, card.SkillOpen, openInput("act-r2n-ticket", string(proposal), a.approve(t, proposal, nil)))
			if state(task) != "TASK_STATE_FAILED" || reason(task) != want || strings.Contains(statusText(task), "refused") {
				t.Fatalf("state %s reason %q text %q", state(task), reason(task), statusText(task))
			}
			expired := a.approve(t, proposal, func(c map[string]any) {
				c["iat"], c["exp"] = time.Now().Add(-16*time.Minute).Unix(), time.Now().Add(-2*time.Minute).Unix()
			})
			redelivered := a.sendRaw(t, card.SkillOpen, openInput("act-r2n-ticket", string(proposal), expired))
			if state(redelivered) != "TASK_STATE_FAILED" || reason(redelivered) != want {
				t.Fatalf("redelivered state %s reason %q, want %s", state(redelivered), reason(redelivered), want)
			}
		})
	}
}

// Until PR 9 every caller is anonymous: tasks belong to one shared owner, so ListTasks answers as
// comms-agent does with authorization off, instead of the SDK's unauthenticated error.
func TestListTasksServesAnonymousCallers(t *testing.T) {
	a := start(t, nil, false)
	created := a.sendRaw(t, card.SkillPropose, string(fixture(t, "propose-ticket-input.v1", "r2n-signalling-fault")))
	out := a.rpc(t, `{"jsonrpc":"2.0","id":1,"method":"ListTasks","params":{}}`, withV1)
	result, _ := out["result"].(map[string]any)
	tasks, _ := result["tasks"].([]any)
	if len(tasks) != 1 || tasks[0].(map[string]any)["id"] != created["id"] {
		t.Fatalf("%s", mustJSON(out))
	}
}

// An approval that expires after it opened a ticket still gets that ticket back when the same
// action is delivered again (a retry after an outage): a read-only lookup by jti and payload hash.
// Nothing new is ever opened with an expired approval.
func TestAnExpiredApprovalOnlyFindsWhatItAlreadyOpened(t *testing.T) {
	a := start(t, nil, false)
	proposal := proposalFixture(t, "r2n-infrastructure-p2")
	jti := newJTI()
	fresh := a.approve(t, proposal, func(c map[string]any) { c["jti"] = jti })
	first := a.sendRaw(t, card.SkillOpen, openInput("act-r2n-ticket", string(proposal), fresh))
	expire := func(c map[string]any) {
		c["iat"], c["exp"] = time.Now().Add(-16*time.Minute).Unix(), time.Now().Add(-2*time.Minute).Unix()
	}
	again := a.sendRaw(t, card.SkillOpen, openInput("act-r2n-ticket", string(proposal),
		a.approve(t, proposal, func(c map[string]any) { expire(c); c["jti"] = jti })))
	if state(again) != "TASK_STATE_COMPLETED" || !bytes.Equal(artifact(t, again), artifact(t, first)) {
		t.Fatalf("redelivery after expiry = %v, want the first ticket", again)
	}
	tampered := bytes.Replace(proposal, []byte(`"P2"`), []byte(`"P1"`), 1)
	for name, body := range map[string]string{
		"a jti never used": openInput("act-r2n-ticket", string(proposal), a.approve(t, proposal, expire)),
		"another payload": openInput("act-r2n-ticket", string(tampered),
			a.approve(t, proposal, func(c map[string]any) { expire(c); c["jti"] = jti })),
	} {
		task := a.sendRaw(t, card.SkillOpen, body)
		if state(task) != "TASK_STATE_REJECTED" || reason(task) != string(approval.Expired) {
			t.Fatalf("%s = %s %s, want rejected %s", name, state(task), reason(task), approval.Expired)
		}
	}
	if n := a.store.Len(); n != 1 {
		t.Fatalf("%d tickets, want 1", n)
	}
}
