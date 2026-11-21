package server

import (
	"cmp"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"iter"
	"log/slog"
	"strings"
	"time"

	"github.com/a2aproject/a2a-go/v2/a2a"
	"github.com/a2aproject/a2a-go/v2/a2asrv"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/approval"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/auth"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/card"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/contracts"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/telemetry"
	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/tickets"
)

// Metadata keys shared with the other agents.
const (
	SkillKey  = "mesh.skill"
	UsageKey  = "mesh.usage"
	ReasonKey = "mesh.reason"
)

// Skills is the executor of propose_ticket and open_ticket. Every task ends at once in a terminal
// state with mesh.usage (usage.v1: model rules, zero tokens, no LLM) in its metadata; a failed or
// rejected task carries a fixed reason code in mesh.reason and its status message, never input.
type Skills struct {
	Validator    *contracts.Validator
	Policy       tickets.Policy
	Verifier     *approval.Verifier
	Port         tickets.Port
	Now          func() time.Time
	Logger       *slog.Logger
	Telemetry    *telemetry.Recorder
	AuthRequired bool
}

func (s *Skills) telemetry() *telemetry.Recorder {
	if s.Telemetry == nil {
		return telemetry.Noop()
	}
	return s.Telemetry
}

var _ a2asrv.AgentExecutor = (*Skills)(nil)

// outcome is how a skill ended: an artifact, or a reason code with a short human text.
type outcome struct {
	state    a2a.TaskState
	artifact json.RawMessage
	name     string
	reason   string
	detail   string
}

func failed(reason, detail string) outcome {
	return outcome{state: a2a.TaskStateFailed, reason: reason, detail: detail}
}

func rejected(reason string) outcome { return outcome{state: a2a.TaskStateRejected, reason: reason} }

// Execute implements a2asrv.AgentExecutor.
func (s *Skills) Execute(ctx context.Context, ec *a2asrv.ExecutorContext) iter.Seq2[a2a.Event, error] {
	return func(yield func(a2a.Event, error) bool) {
		rec := s.telemetry()
		ctx, agentSpan := rec.StartInvokeAgent(ctx, card.Name, card.Version)
		defer agentSpan.End()

		skill, _ := ec.Message.Metadata[SkillKey].(string)
		caller, hasCaller := auth.CallerFrom(ctx)
		var result outcome
		data, ok := dataPart(ctx, ec.Message)
		switch {
		case skill != card.SkillPropose && skill != card.SkillOpen:
			telemetry.Fail(agentSpan, "skill_unknown")
			result = failed("skill_unknown", SkillKey+" must be "+card.SkillPropose+" or "+card.SkillOpen)
		case s.AuthRequired && !hasCaller:
			telemetry.Fail(agentSpan, "missing_bearer")
			result = rejected("missing_bearer")
		case hasCaller && skill == card.SkillPropose && !caller.HasAnyScope(card.ScopePropose):
			telemetry.Fail(agentSpan, "insufficient_scope")
			result = rejected("insufficient_scope")
		case hasCaller && skill == card.SkillOpen && !caller.HasAnyScope(card.ScopeOpen):
			telemetry.Fail(agentSpan, "insufficient_scope")
			result = rejected("insufficient_scope")
		case !ok:
			result = failed("input_not_one_data_part", "send exactly one data part with the skill's input")
		case skill == card.SkillPropose:
			result = s.propose(data)
		default:
			result = s.open(ctx, data)
		}
		if result.reason != "" {
			s.Logger.Info("task not completed", "skill", skill, "task", ec.TaskID, "state", result.state, "reason", result.reason)
		}
		yield(s.task(ec, skill, result, data), nil)
	}
}

// Cancel implements a2asrv.AgentExecutor; tasks end as they start, so there is never work to stop.
func (s *Skills) Cancel(_ context.Context, ec *a2asrv.ExecutorContext) iter.Seq2[a2a.Event, error] {
	return func(yield func(a2a.Event, error) bool) {
		yield(a2a.NewStatusUpdateEvent(ec, a2a.TaskStateCanceled, nil), nil)
	}
}

func (s *Skills) propose(data []byte) outcome {
	in, err := contracts.Decode[contracts.ProposeTicketInput](s.Validator, "propose-ticket-input.v1", data)
	if err != nil {
		return invalid(err)
	}
	proposal, err := s.Policy.Propose(in)
	if err != nil {
		return failed(err.Error(), "the ticket rules cannot propose a ticket for this input")
	}
	if tickets.CheckDedupeKey(proposal) != nil {
		return failed("output_off_contract", "the agent produced a proposal with a wrong dedupe_key")
	}
	return s.output("ticket-proposal.v1", proposal)
}

func (s *Skills) open(ctx context.Context, data []byte) outcome {
	rec := s.telemetry()
	ctx, span := rec.StartSideEffect(ctx, card.SkillOpen)
	defer span.End()

	result := s.openTicket(ctx, data)
	isFailed := result.state != a2a.TaskStateCompleted
	code := "opened"
	if isFailed {
		code = result.reason
	}
	rec.RecordSideEffect(ctx, span, card.SkillOpen, code, isFailed)
	return result
}

func (s *Skills) openTicket(ctx context.Context, data []byte) outcome {
	in, err := contracts.Decode[contracts.OpenTicketInput](s.Validator, "open-ticket-input.v1", data)
	if err != nil {
		return invalid(err)
	}
	var raw struct {
		Proposal json.RawMessage `json:"proposal"`
	}
	_ = json.Unmarshal(data, &raw) // valid and strict-parsed by Decode: this is the proposal as received
	payload, err := contracts.CanonicalSHA256(raw.Proposal)
	if err != nil {
		return failed("input_not_canonical", "the proposal cannot be hashed exactly")
	}
	claims, err := s.Verifier.Verify(in.Approval, approval.Binding{
		Skill: card.SkillOpen, ActionID: in.ActionID, IncidentID: in.Proposal.IncidentID, PayloadSHA256: payload,
	})
	if errors.Is(err, approval.Expired) && claims.JTI != "" && in.Proposal.ActionID == in.ActionID {
		return s.redelivered(ctx, claims.JTI, payload, in.Proposal)
	}
	if err != nil {
		rejection := approval.Malformed // Verify only returns Rejections; anything else fails closed too
		errors.As(err, &rejection)
		return rejected(string(rejection))
	}
	if in.Proposal.ActionID != in.ActionID {
		return rejected("proposal_action_mismatch")
	}
	if err := tickets.CheckDedupeKey(in.Proposal); err != nil {
		return rejected(err.Error())
	}
	token := sha256.Sum256([]byte(in.Approval)) // legacy-to-ai keeps this, never the token
	ref, err := s.Port.Open(ctx, tickets.OpenRequest{Proposal: in.Proposal, PayloadSHA256: payload, JTI: claims.JTI,
		Approver: claims.Subject, ApprovalSHA256: hex.EncodeToString(token[:])})
	switch {
	case errors.Is(err, tickets.ErrConflict), errors.Is(err, tickets.ErrJTIReused):
		return rejected(err.Error())
	case errors.Is(err, tickets.ErrPortUnavailable):
		return failed(err.Error(), "the ticket port cannot open tickets")
	case err != nil:
		s.Logger.Error("ticket store failed", "error", err)
		return failed("ticket_store_unavailable", "the ticket store did not answer; retrying is safe")
	}
	s.Logger.Info("ticket opened", "ticket_id", ref.TicketID, "external_ref", ref.ExternalRef, "port", ref.Port)
	return s.output("ticket-ref.v1", ref)
}

// redelivered answers an approval that expired after it was used: the ticket it opened when its jti
// authorised exactly this proposal (a redelivery, ADR-0006), read-only; otherwise it is expired.
func (s *Skills) redelivered(ctx context.Context, jti, payload string, proposal contracts.TicketProposal) outcome {
	ref, err := s.Port.Redelivered(ctx, jti, payload, proposal)
	switch {
	case errors.Is(err, tickets.ErrNotFound):
		return rejected(string(approval.Expired))
	case errors.Is(err, tickets.ErrPortUnavailable):
		return failed(err.Error(), "the ticket port cannot open tickets")
	case err != nil:
		s.Logger.Error("ticket store failed", "error", err)
		return failed("ticket_store_unavailable", "the ticket store did not answer; retrying is safe")
	}
	s.Logger.Info("expired approval redelivered", "ticket_id", ref.TicketID, "external_ref", ref.ExternalRef)
	return s.output("ticket-ref.v1", ref)
}

// output checks what a skill produced against its contract before it leaves (fail closed).
func (s *Skills) output(contract string, value any) outcome {
	doc, err := json.Marshal(value)
	if err == nil {
		err = s.Validator.Validate(contract, doc)
	}
	if err != nil {
		return failed("output_off_contract", "the agent produced an output that breaks "+contract)
	}
	return outcome{state: a2a.TaskStateCompleted, artifact: doc, name: strings.TrimSuffix(contract, ".v1")}
}

// invalid reports at most five broken rules as pointer and keyword, pointers cut to 64 bytes:
// enough to fix the input, never its values.
func invalid(err error) outcome {
	var contractErr *contracts.Error
	if !errors.As(err, &contractErr) {
		return failed("input_invalid", "the input breaks its contract")
	}
	parts := make([]string, 0, 5)
	for _, v := range contractErr.Violations[:min(5, len(contractErr.Violations))] {
		pointer := cmp.Or(v.Pointer, "/")
		if len(pointer) > 64 {
			pointer = pointer[:64]
		}
		parts = append(parts, strings.ToValidUTF8(pointer, "")+" "+v.Keyword)
	}
	return failed("input_invalid", contractErr.Contract+" rejected: "+strings.Join(parts, "; "))
}

func (s *Skills) task(ec *a2asrv.ExecutorContext, skill string, result outcome, data []byte) *a2a.Task {
	now := s.Now().UTC()
	task := &a2a.Task{
		ID: ec.TaskID, ContextID: ec.ContextID, History: []*a2a.Message{digest(ec.Message, data)},
		Status:   a2a.TaskStatus{State: result.state, Timestamp: &now},
		Metadata: map[string]any{UsageKey: map[string]any{"model": "rules", "input_tokens": 0, "output_tokens": 0, "cost_usd": 0}},
	}
	if result.artifact != nil {
		var value any
		_ = json.Unmarshal(result.artifact, &value) // generic JSON values: the task store copies them with gob
		task.Artifacts = []*a2a.Artifact{{ID: a2a.NewArtifactID(), Name: result.name, Parts: []*a2a.Part{a2a.NewDataPart(value)}}}
	}
	if result.reason != "" {
		task.Metadata[ReasonKey] = result.reason
		text := skill + " " + strings.ToLower(strings.TrimPrefix(string(result.state), "TASK_STATE_")) + ": " + result.reason
		if result.detail != "" {
			text += " (" + result.detail + ")"
		}
		task.Status.Message = a2a.NewMessageForTask(a2a.MessageRoleAgent, ec, a2a.NewTextPart(text))
	}
	return task
}

// digest is the request message as the task history keeps it: the input replaced by its SHA-256
// and size, and an approval token by its SHA-256. Tasks are readable by any caller until PR 9 and
// inputs reach 256 KiB, so the store holds neither tokens nor inputs, only what identifies them.
func digest(message *a2a.Message, data []byte) *a2a.Message {
	kept := *message
	summary := map[string]any{"input_parts": len(message.Parts)}
	if data != nil {
		summary = map[string]any{"input_sha256": sha256Hex(data), "input_bytes": len(data)}
		var input struct {
			Approval string `json:"approval"`
		}
		if json.Unmarshal(data, &input) == nil && input.Approval != "" {
			summary["approval_sha256"] = sha256Hex([]byte(input.Approval))
		}
	}
	kept.Parts = []*a2a.Part{a2a.NewDataPart(summary)}
	return &kept
}

func sha256Hex(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

// dataPart returns the bytes of the message's only part, which must be a data part, exactly as
// the request carried them (the gate keeps the raw body in the context): the strict parser and the
// approval hash then see what the client sent, not what the SDK decoded.
func dataPart(ctx context.Context, message *a2a.Message) ([]byte, bool) {
	if message == nil || len(message.Parts) != 1 {
		return nil, false
	}
	if _, ok := message.Parts[0].Content.(a2a.Data); !ok {
		return nil, false
	}
	body, _ := ctx.Value(rawBodyKey{}).([]byte)
	var request struct {
		Params struct {
			Message struct {
				Parts []struct {
					Data json.RawMessage `json:"data"`
				} `json:"parts"`
			} `json:"message"`
		} `json:"params"`
	}
	if json.Unmarshal(body, &request) != nil || len(request.Params.Message.Parts) != 1 || len(request.Params.Message.Parts[0].Data) == 0 {
		return nil, false
	}
	return request.Params.Message.Parts[0].Data, true
}
