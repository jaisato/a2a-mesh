package server

import (
	"context"
	"errors"
	"iter"
	"strings"
	"time"

	"github.com/a2aproject/a2a-go/v2/a2a"
	"github.com/a2aproject/a2a-go/v2/a2asrv"
)

// Conformance adds the executor behaviours the A2A TCK (1.0.0.alpha3,
// scenarios/core_operations.feature) selects by messageId prefix, so its lifecycle tests have tasks
// to work on; every other message goes to the skills. main only wires it with
// MESH_A2A_CONFORMANCE_SCENARIOS=true and MESH_ENV local or test.
type Conformance struct {
	Skills a2asrv.AgentExecutor
	Now    func() time.Time
}

var _ a2asrv.AgentExecutor = (*Conformance)(nil)

// Execute implements a2asrv.AgentExecutor.
func (c *Conformance) Execute(ctx context.Context, ec *a2asrv.ExecutorContext) iter.Seq2[a2a.Event, error] {
	id := ""
	if ec.Message != nil {
		id = ec.Message.ID
	}
	done := func(state a2a.TaskState, message *a2a.Message, parts ...*a2a.Part) iter.Seq2[a2a.Event, error] {
		now := c.Now().UTC()
		task := &a2a.Task{ID: ec.TaskID, ContextID: ec.ContextID, History: []*a2a.Message{ec.Message},
			Status: a2a.TaskStatus{State: state, Message: message, Timestamp: &now}}
		if len(parts) > 0 {
			task.Artifacts = []*a2a.Artifact{{ID: a2a.NewArtifactID(), Parts: parts}}
		}
		return single(task, nil)
	}
	file := func(content a2a.PartContent) *a2a.Part {
		return &a2a.Part{Content: content, Filename: "output.txt", MediaType: "text/plain"}
	}
	// Longest prefixes first: tck-artifact-file-url also starts with tck-artifact-file.
	switch {
	case strings.HasPrefix(id, "tck-complete-task"):
		return done(a2a.TaskStateCompleted, a2a.NewMessageForTask(a2a.MessageRoleAgent, ec, a2a.NewTextPart("Hello from TCK")))
	case strings.HasPrefix(id, "tck-artifact-text"):
		return done(a2a.TaskStateCompleted, nil, a2a.NewTextPart("Generated text content"))
	case strings.HasPrefix(id, "tck-artifact-file-url"):
		return done(a2a.TaskStateCompleted, nil, file(a2a.URL("https://example.com/output.txt")))
	case strings.HasPrefix(id, "tck-artifact-file"):
		return done(a2a.TaskStateCompleted, nil, file(a2a.Raw("tck")))
	case strings.HasPrefix(id, "tck-artifact-data"):
		return done(a2a.TaskStateCompleted, nil, a2a.NewDataPart(map[string]any{"key": "value", "count": float64(42)}))
	case strings.HasPrefix(id, "tck-message-response"):
		return single(a2a.NewMessage(a2a.MessageRoleAgent, a2a.NewTextPart("Direct message response")), nil)
	case strings.HasPrefix(id, "tck-input-required"):
		return done(a2a.TaskStateInputRequired, nil)
	case strings.HasPrefix(id, "tck-reject-task"):
		return single(nil, errors.New("rejected"))
	}
	return c.Skills.Execute(ctx, ec)
}

// Cancel implements a2asrv.AgentExecutor.
func (c *Conformance) Cancel(ctx context.Context, ec *a2asrv.ExecutorContext) iter.Seq2[a2a.Event, error] {
	return c.Skills.Cancel(ctx, ec)
}

func single(event a2a.Event, err error) iter.Seq2[a2a.Event, error] {
	return func(yield func(a2a.Event, error) bool) { yield(event, err) }
}
