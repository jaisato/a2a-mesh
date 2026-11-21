package server

import (
	"bytes"
	"context"
	"crypto"
	"crypto/ecdsa"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"log/slog"
	"math/big"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/a2aproject/a2a-go/v2/a2a"
	"github.com/a2aproject/a2a-go/v2/a2asrv"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/approval"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/approvaltest"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/auth"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/card"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/contracts"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/jose"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/tickets"
)

const testAuthIssuer = "https://auth.mesh.jasato.com/realms/mesh"

type securedAgent struct {
	*agent
	idpKey      *rsa.PrivateKey
	strangerKey *rsa.PrivateKey
}

func startSecured(t *testing.T) *securedAgent {
	t.Helper()
	idpKey, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	strangerKey, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	jwksDoc, _ := json.Marshal(map[string]any{
		"keys": []map[string]any{
			{
				"kty": "RSA",
				"use": "sig",
				"alg": "RS256",
				"kid": "kc-rsa-1",
				"n":   base64.RawURLEncoding.EncodeToString(idpKey.N.Bytes()),
				"e":   base64.RawURLEncoding.EncodeToString(big.NewInt(int64(idpKey.E)).Bytes()),
			},
		},
	})
	jwksSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write(jwksDoc)
	}))
	t.Cleanup(jwksSrv.Close)

	verifier, err := auth.NewVerifier(auth.Config{
		JWKSURL:  jwksSrv.URL,
		Issuer:   testAuthIssuer,
		Audience: card.Name,
	})
	if err != nil {
		t.Fatal(err)
	}
	v, err := contracts.New()
	if err != nil {
		t.Fatal(err)
	}
	policy, err := tickets.DefaultPolicy()
	if err != nil {
		t.Fatal(err)
	}
	signingKey, err := jose.LoadPrivateKey(filepath.Join(fixtures, "agent-card-signing", "test-key.pem"))
	if err != nil {
		t.Fatal(err)
	}
	signed, err := card.Sign(t.Context(), card.Unsigned("http://ops.test.invalid"), signingKey, "http://ops.test.invalid/.well-known/jwks.json")
	if err != nil {
		t.Fatal(err)
	}
	a := &agent{signed: signed, approver: approvaltest.NewKey(t), store: tickets.NewMemory(time.Now), v: v}
	pinned := map[string]*ecdsa.PublicKey{a.approver.Kid: &a.approver.Private.PublicKey}
	skills := &Skills{
		Validator:    v,
		Policy:       policy,
		Port:         a.store,
		Now:          time.Now,
		Logger:       slog.New(slog.DiscardHandler),
		Verifier:     approval.NewVerifier(pinned, v, card.Name, time.Now),
		AuthRequired: true,
	}
	tasks := NewTasksWithAuth(DefaultMaxTasks, DefaultTaskTTL, time.Now, true)
	srv := httptest.NewServer(NewWithAuth(signed, skills, tasks, slog.New(slog.DiscardHandler), nil, verifier))
	t.Cleanup(srv.Close)
	a.url = srv.URL
	return &securedAgent{agent: a, idpKey: idpKey, strangerKey: strangerKey}
}

func (s *securedAgent) mint(t *testing.T, key *rsa.PrivateKey, sub, aud, scope string, expOffset time.Duration) string {
	t.Helper()
	now := time.Now()
	header, _ := json.Marshal(map[string]any{"alg": "RS256", "kid": "kc-rsa-1"})
	claims, _ := json.Marshal(map[string]any{
		"iss":   testAuthIssuer,
		"sub":   sub,
		"azp":   sub,
		"aud":   aud,
		"scope": scope,
		"iat":   now.Add(-5 * time.Second).Unix(),
		"exp":   now.Add(expOffset).Unix(),
	})
	hSeg := base64.RawURLEncoding.EncodeToString(header)
	pSeg := base64.RawURLEncoding.EncodeToString(claims)
	digest := sha256.Sum256([]byte(hSeg + "." + pSeg))
	sig, err := rsa.SignPKCS1v15(rand.Reader, key, crypto.SHA256, digest[:])
	if err != nil {
		t.Fatal(err)
	}
	return hSeg + "." + pSeg + "." + base64.RawURLEncoding.EncodeToString(sig)
}

func assertAuthProblem(t *testing.T, res response, status int, code, wwwAuth string) {
	t.Helper()
	if res.status != status || res.header.Get("Content-Type") != "application/problem+json" ||
		res.header.Get("WWW-Authenticate") != wwwAuth {
		t.Fatalf("got %d ct=%q www=%q body=%s", res.status, res.header.Get("Content-Type"), res.header.Get("WWW-Authenticate"), res.body)
	}
	var body map[string]any
	if json.Unmarshal(res.body, &body) != nil || body["code"] != code || body["error"] != nil {
		t.Fatalf("problem body = %s, want code=%q", res.body, code)
	}
}

func TestSecuredOpsAgentAuthMatrixTaskIsolationAndTwoCredentials(t *testing.T) {
	s := startSecured(t)

	// Public endpoints stay accessible without Bearer token.
	for _, path := range []string{"/.well-known/agent-card.json", "/.well-known/jwks.json", "/healthz"} {
		res := s.do(t, http.MethodGet, path, "", nil, nil)
		if res.status != http.StatusOK {
			t.Fatalf("GET %s = %d", path, res.status)
		}
		if path == "/.well-known/agent-card.json" && !strings.Contains(string(res.body), `"securitySchemes"`) {
			t.Fatalf("card missing securitySchemes: %s", res.body)
		}
	}

	proposeData := string(fixture(t, "propose-ticket-input.v1", "r2n-signalling-fault"))
	sendBody := func(skill, data string) string {
		return `{"jsonrpc":"2.0","id":"1","method":"SendMessage","params":{"message":{"messageId":"m-` +
			fmt.Sprint(time.Now().UnixNano()) + `","role":"ROLE_USER","metadata":{"mesh.skill":"` + skill +
			`"},"parts":[{"data":` + data + `}]}}}`
	}

	// 401 negative cases: missing, wrong aud, expired, forged, alg:none.
	assertAuthProblem(t, s.do(t, http.MethodPost, "/", "application/json", withV1, strings.NewReader(sendBody(card.SkillPropose, proposeData))),
		http.StatusUnauthorized, "missing_bearer", `Bearer realm="a2a-mesh"`)

	wrongAud := s.mint(t, s.idpKey, "worker", "comms-agent", card.ScopePropose, 5*time.Minute)
	assertAuthProblem(t, s.do(t, http.MethodPost, "/", "application/json", map[string]string{"A2A-Version": "1.0", "Authorization": "Bearer " + wrongAud},
		strings.NewReader(sendBody(card.SkillPropose, proposeData))),
		http.StatusUnauthorized, "invalid_audience", `Bearer realm="a2a-mesh"`)

	expired := s.mint(t, s.idpKey, "worker", card.Name, card.ScopePropose, -2*time.Minute)
	assertAuthProblem(t, s.do(t, http.MethodPost, "/", "application/json", map[string]string{"A2A-Version": "1.0", "Authorization": "Bearer " + expired},
		strings.NewReader(sendBody(card.SkillPropose, proposeData))),
		http.StatusUnauthorized, "token_expired", `Bearer realm="a2a-mesh"`)

	forged := s.mint(t, s.strangerKey, "worker", card.Name, card.ScopePropose, 5*time.Minute)
	forgedRes := s.do(t, http.MethodPost, "/", "application/json", map[string]string{"A2A-Version": "1.0", "Authorization": "Bearer " + forged},
		strings.NewReader(sendBody(card.SkillPropose, proposeData)))
	assertAuthProblem(t, forgedRes, http.StatusUnauthorized, "invalid_token", `Bearer realm="a2a-mesh"`)
	if strings.Contains(string(forgedRes.body), forged) {
		t.Fatal("forged token leaked in error body")
	}

	algNone := base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"none","kid":"kc-rsa-1"}`)) + "." +
		base64.RawURLEncoding.EncodeToString([]byte(`{"iss":"`+testAuthIssuer+`","sub":"w","aud":"ops-agent","scope":"a2a:propose_ticket"}`)) + "."
	assertAuthProblem(t, s.do(t, http.MethodPost, "/", "application/json", map[string]string{"A2A-Version": "1.0", "Authorization": "Bearer " + algNone},
		strings.NewReader(sendBody(card.SkillPropose, proposeData))),
		http.StatusUnauthorized, "disallowed_algorithm", `Bearer realm="a2a-mesh"`)

	// 403 wrong scope: open_ticket token calling propose_ticket.
	openOnly := s.mint(t, s.idpKey, "worker-open", card.Name, card.ScopeOpen, 5*time.Minute)
	assertAuthProblem(t, s.do(t, http.MethodPost, "/", "application/json", map[string]string{"A2A-Version": "1.0", "Authorization": "Bearer " + openOnly},
		strings.NewReader(sendBody(card.SkillPropose, proposeData))),
		http.StatusForbidden, "insufficient_scope", `Bearer error="insufficient_scope"`)

	// Cross-caller task isolation on GetTask and ListTasks.
	callerA := s.mint(t, s.idpKey, "caller-a", card.Name, card.ScopePropose, 5*time.Minute)
	callerB := s.mint(t, s.idpKey, "caller-b", card.Name, card.ScopePropose, 5*time.Minute)

	outA := s.rpc(t, sendBody(card.SkillPropose, proposeData), map[string]string{"A2A-Version": "1.0", "Authorization": "Bearer " + callerA})
	taskA := outA["result"].(map[string]any)["task"].(map[string]any)["id"].(string)
	outB := s.rpc(t, sendBody(card.SkillPropose, proposeData), map[string]string{"A2A-Version": "1.0", "Authorization": "Bearer " + callerB})
	taskB := outB["result"].(map[string]any)["task"].(map[string]any)["id"].(string)

	if got := s.rpc(t, `{"jsonrpc":"2.0","id":1,"method":"GetTask","params":{"id":"`+taskA+`"}}`,
		map[string]string{"A2A-Version": "1.0", "Authorization": "Bearer " + callerA}); got["error"] != nil {
		t.Fatalf("caller A own task = %v", got)
	}
	crossGet := s.rpc(t, `{"jsonrpc":"2.0","id":2,"method":"GetTask","params":{"id":"`+taskB+`"}}`,
		map[string]string{"A2A-Version": "1.0", "Authorization": "Bearer " + callerA})
	if code, _ := errorOf(t, crossGet); code != -32001 {
		t.Fatalf("cross-caller GetTask = %v, want -32001", crossGet)
	}
	listA := s.rpc(t, `{"jsonrpc":"2.0","id":3,"method":"ListTasks","params":{}}`,
		map[string]string{"A2A-Version": "1.0", "Authorization": "Bearer " + callerA})
	tasksA := listA["result"].(map[string]any)["tasks"].([]any)
	if len(tasksA) != 1 || tasksA[0].(map[string]any)["id"] != taskA {
		t.Fatalf("caller A ListTasks = %v, want only %s", tasksA, taskA)
	}

	// Two-credential invariant on open_ticket.
	proposal := proposalFixture(t, "r2n-infrastructure-p2")
	approvedBody := openInput("act-r2n-ticket", string(proposal), s.approve(t, proposal, nil))

	// Valid approval WITHOUT a2a:open_ticket scope -> HTTP 403, 0 tickets opened.
	assertAuthProblem(t, s.do(t, http.MethodPost, "/", "application/json", map[string]string{"A2A-Version": "1.0", "Authorization": "Bearer " + callerA},
		strings.NewReader(sendBody(card.SkillOpen, approvedBody))),
		http.StatusForbidden, "insufficient_scope", `Bearer error="insufficient_scope"`)
	if s.store.Len() != 0 {
		t.Fatal("ticket opened despite 403 insufficient_scope")
	}

	// Valid a2a:open_ticket scope WITH tampered approval payload -> REJECTED, 0 tickets opened.
	tampered := bytes.Replace(proposal, []byte(`"P2"`), []byte(`"P1"`), 1)
	tamperedBody := openInput("act-r2n-ticket", string(tampered), s.approve(t, proposal, nil))
	rejOut := s.rpc(t, sendBody(card.SkillOpen, tamperedBody), map[string]string{"A2A-Version": "1.0", "Authorization": "Bearer " + openOnly})
	rejTask := rejOut["result"].(map[string]any)["task"].(map[string]any)
	if state(rejTask) != "TASK_STATE_REJECTED" || reason(rejTask) != "approval_payload" || s.store.Len() != 0 {
		t.Fatalf("tampered open = %v, store len = %d", rejTask, s.store.Len())
	}

	// BOTH valid credentials -> COMPLETED and 1 ticket opened!
	okOut := s.rpc(t, sendBody(card.SkillOpen, approvedBody), map[string]string{"A2A-Version": "1.0", "Authorization": "Bearer " + openOnly})
	okTask := okOut["result"].(map[string]any)["task"].(map[string]any)
	if state(okTask) != "TASK_STATE_COMPLETED" || s.store.Len() != 1 {
		t.Fatalf("approved open = %v, store len = %d", okTask, s.store.Len())
	}
}

func TestSkillsEnforcesScopesInDepth(t *testing.T) {
	skills := &Skills{
		Now:          time.Now,
		Logger:       slog.New(slog.DiscardHandler),
		AuthRequired: true,
	}
	run := func(ctx context.Context, skill string) *a2a.Task {
		msg := a2a.NewMessage(a2a.MessageRoleUser, a2a.NewTextPart("x"))
		msg.Metadata = map[string]any{SkillKey: skill}
		ec := &a2asrv.ExecutorContext{TaskID: "t-1", ContextID: "c-1", Message: msg}
		for ev, err := range skills.Execute(ctx, ec) {
			if err != nil {
				t.Fatal(err)
			}
			if task, ok := ev.(*a2a.Task); ok {
				return task
			}
		}
		t.Fatal("no task yielded")
		return nil
	}

	noCaller := run(t.Context(), card.SkillPropose)
	if noCaller.Status.State != a2a.TaskStateRejected || noCaller.Metadata[ReasonKey] != "missing_bearer" {
		t.Fatalf("no caller = %+v", noCaller)
	}
	wrongForOpen := run(auth.WithCaller(t.Context(), auth.Caller{Subject: "w", Scopes: map[string]bool{card.ScopePropose: true}}), card.SkillOpen)
	if wrongForOpen.Status.State != a2a.TaskStateRejected || wrongForOpen.Metadata[ReasonKey] != "insufficient_scope" {
		t.Fatalf("wrong scope for open = %+v", wrongForOpen)
	}
	wrongForPropose := run(auth.WithCaller(t.Context(), auth.Caller{Subject: "w", Scopes: map[string]bool{card.ScopeOpen: true}}), card.SkillPropose)
	if wrongForPropose.Status.State != a2a.TaskStateRejected || wrongForPropose.Metadata[ReasonKey] != "insufficient_scope" {
		t.Fatalf("wrong scope for propose = %+v", wrongForPropose)
	}
}
