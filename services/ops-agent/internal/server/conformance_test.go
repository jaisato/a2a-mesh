package server

import (
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/card"
)

func (a *agent) tck(t *testing.T, messageID string) map[string]any {
	t.Helper()
	return a.rpc(t, `{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"message":{"messageId":"`+messageID+
		`","role":"ROLE_USER","parts":[{"text":"tck"}]}}}`, withV1)
}

func TestConformanceScenarios(t *testing.T) {
	a := start(t, nil, true)
	for prefix, want := range map[string]string{
		"tck-complete-task":     `"text":"Hello from TCK"`,
		"tck-artifact-text":     `"text":"Generated text content"`,
		"tck-artifact-file-url": `"url":"https://example.com/output.txt"`,
		"tck-artifact-file":     `"raw":"dGNr"`,
		"tck-artifact-data":     `"data":{"count":42,"key":"value"}`,
	} {
		t.Run(prefix, func(t *testing.T) {
			out := a.tck(t, prefix+"-1")
			task := out["result"].(map[string]any)["task"].(map[string]any)
			if state(task) != "TASK_STATE_COMPLETED" || !strings.Contains(string(mustJSON(task)), want) {
				t.Fatalf("%s", mustJSON(out))
			}
		})
	}
	if out := a.tck(t, "tck-message-response-1"); !strings.Contains(string(mustJSON(out["result"])), "Direct message response") {
		t.Fatalf("%s", mustJSON(out))
	}
	if out := a.tck(t, "tck-reject-task-1"); out["error"] == nil {
		t.Fatalf("the reject scenario must fail the call: %s", mustJSON(out))
	}

	waiting := a.tck(t, "tck-input-required-1")["result"].(map[string]any)["task"].(map[string]any)
	if state(waiting) != "TASK_STATE_INPUT_REQUIRED" {
		t.Fatalf("%v", waiting)
	}
	// a2a-go v2.8.0 can still hold the finished execution for a moment after SendMessage returns,
	// and a CancelTask that lands on it resolves to TaskNotCancelable (its TODO in
	// internal/taskexec/local_manager.go). A client retries, as here.
	var canceled map[string]any
	for deadline := time.Now().Add(5 * time.Second); ; time.Sleep(10 * time.Millisecond) {
		canceled = a.rpc(t, `{"jsonrpc":"2.0","id":2,"method":"CancelTask","params":{"id":"`+waiting["id"].(string)+`"}}`, withV1)
		if !strings.Contains(string(mustJSON(canceled)), "TASK_NOT_CANCELABLE") || time.Now().After(deadline) {
			break
		}
	}
	if result, ok := canceled["result"].(map[string]any); !ok || state(result) != "TASK_STATE_CANCELED" {
		t.Fatalf("%s", mustJSON(canceled))
	}
	got := a.rpc(t, `{"jsonrpc":"2.0","id":3,"method":"GetTask","params":{"id":"`+waiting["id"].(string)+`"}}`, withV1)
	if state(got["result"].(map[string]any)) != "TASK_STATE_CANCELED" {
		t.Fatalf("%s", mustJSON(got))
	}

	// Anything else still reaches the real skills.
	task := a.sendRaw(t, card.SkillPropose, string(fixture(t, "propose-ticket-input.v1", "r2n-signalling-fault")))
	var proposal map[string]any
	_ = json.Unmarshal(artifact(t, task), &proposal)
	if state(task) != "TASK_STATE_COMPLETED" || proposal["priority"] != "P2" {
		t.Fatalf("%v", task)
	}
}
