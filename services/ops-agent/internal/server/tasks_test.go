package server

import (
	"errors"
	"fmt"
	"testing"
	"time"

	"github.com/a2aproject/a2a-go/v2/a2a"
	"github.com/a2aproject/a2a-go/v2/a2asrv/taskstore"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/auth"
)

type clock struct{ now time.Time }

func (c *clock) Now() time.Time { return c.now }

func (c *clock) tick(d time.Duration) { c.now = c.now.Add(d) }

func newTask(id string, state a2a.TaskState) *a2a.Task {
	return &a2a.Task{ID: a2a.TaskID(id), ContextID: "ctx-" + id, Status: a2a.TaskStatus{State: state},
		History:   []*a2a.Message{a2a.NewMessage(a2a.MessageRoleUser, a2a.NewTextPart("h1")), a2a.NewMessage(a2a.MessageRoleUser, a2a.NewTextPart("h2"))},
		Artifacts: []*a2a.Artifact{{ID: "a", Parts: []*a2a.Part{a2a.NewTextPart("x")}}}}
}

func create(t *testing.T, s *Tasks, c *clock, id string, state a2a.TaskState) {
	t.Helper()
	if _, err := s.Create(t.Context(), newTask(id, state)); err != nil {
		t.Fatalf("create %s: %v", id, err)
	}
	c.tick(time.Second)
}

func present(t *testing.T, s *Tasks, id string) bool {
	t.Helper()
	_, err := s.Get(t.Context(), a2a.TaskID(id))
	return err == nil
}

func TestTasksEvictTerminalTasksBeyondTheMaximumAndAfterTheTTL(t *testing.T) {
	c := &clock{now: time.Unix(1795158600, 0)}
	s := NewTasks(3, time.Hour, c.Now)
	create(t, s, c, "done-1", a2a.TaskStateCompleted)
	create(t, s, c, "waiting", a2a.TaskStateInputRequired)
	create(t, s, c, "done-2", a2a.TaskStateRejected)
	create(t, s, c, "done-3", a2a.TaskStateFailed)
	if present(t, s, "done-1") || !present(t, s, "waiting") || !present(t, s, "done-2") || !present(t, s, "done-3") {
		t.Fatal("the oldest terminal task must go first, a running one never")
	}
	c.tick(2 * time.Hour)
	create(t, s, c, "done-4", a2a.TaskStateCompleted)
	if present(t, s, "done-2") || present(t, s, "done-3") || !present(t, s, "waiting") || !present(t, s, "done-4") {
		t.Fatal("terminal tasks past the TTL must go")
	}
	create(t, s, c, "waiting-2", a2a.TaskStateWorking)
	if _, err := s.Create(t.Context(), newTask("waiting-3", a2a.TaskStateWorking)); err != nil || present(t, s, "done-4") {
		t.Fatalf("a terminal task makes room: %v", err)
	}
	if _, err := s.Create(t.Context(), newTask("waiting-4", a2a.TaskStateWorking)); !errors.Is(err, ErrTaskStoreFull) {
		t.Fatalf("with only running tasks left the store refuses to grow: %v", err)
	}
}

func TestTasksVersionsAndCopies(t *testing.T) {
	c := &clock{now: time.Unix(1795158600, 0)}
	s := NewTasks(10, time.Hour, c.Now)
	task := newTask("t1", a2a.TaskStateWorking)
	if v, err := s.Create(t.Context(), task); err != nil || v != 1 {
		t.Fatalf("create = %v, %v", v, err)
	}
	if _, err := s.Create(t.Context(), task); !errors.Is(err, taskstore.ErrTaskAlreadyExists) {
		t.Fatalf("second create: %v", err)
	}
	task.Status.State = a2a.TaskStateCompleted // the caller's copy, not the store's
	stored, _ := s.Get(t.Context(), "t1")
	if stored.Task.Status.State != a2a.TaskStateWorking || stored.Version != 1 || stored.User != anonymousOwner {
		t.Fatalf("stored = %+v", stored)
	}
	if _, err := s.Update(t.Context(), &taskstore.UpdateRequest{Task: task, PrevVersion: 7}); !errors.Is(err, taskstore.ErrConcurrentModification) {
		t.Fatalf("stale update: %v", err)
	}
	if v, err := s.Update(t.Context(), &taskstore.UpdateRequest{Task: task, PrevVersion: 1}); err != nil || v != 2 {
		t.Fatalf("update = %v, %v", v, err)
	}
	if _, err := s.Update(t.Context(), &taskstore.UpdateRequest{Task: newTask("ghost", a2a.TaskStateCompleted)}); !errors.Is(err, a2a.ErrTaskNotFound) {
		t.Fatalf("unknown update: %v", err)
	}
	if _, err := s.Get(t.Context(), "ghost"); !errors.Is(err, a2a.ErrTaskNotFound) {
		t.Fatalf("unknown get: %v", err)
	}
}

func TestTasksListPagesNewestFirst(t *testing.T) {
	c := &clock{now: time.Unix(1795158600, 0)}
	s := NewTasks(10, time.Hour, c.Now)
	for i := range 5 {
		create(t, s, c, fmt.Sprintf("t%d", i), a2a.TaskStateCompleted)
	}
	create(t, s, c, "w", a2a.TaskStateInputRequired)
	var seen []a2a.TaskID
	token := ""
	for {
		page, err := s.List(t.Context(), &a2a.ListTasksRequest{PageSize: 2, PageToken: token, Status: a2a.TaskStateCompleted})
		if err != nil {
			t.Fatal(err)
		}
		if page.TotalSize != 5 || page.PageSize != 2 {
			t.Fatalf("page = %+v", page)
		}
		for _, task := range page.Tasks {
			seen = append(seen, task.ID)
			if task.Artifacts != nil || len(task.History) != 2 {
				t.Fatalf("artifacts must be omitted unless asked, history kept: %+v", task)
			}
		}
		if token = page.NextPageToken; token == "" {
			break
		}
	}
	if fmt.Sprint(seen) != "[t4 t3 t2 t1 t0]" {
		t.Fatalf("order = %v", seen)
	}
	zero, one := 0, 1
	full, err := s.List(t.Context(), &a2a.ListTasksRequest{IncludeArtifacts: true, HistoryLength: &one, ContextID: "ctx-t2"})
	if err != nil || len(full.Tasks) != 1 || len(full.Tasks[0].Artifacts) != 1 || len(full.Tasks[0].History) != 1 || full.Tasks[0].History[0].Parts[0].Text() != "h2" {
		t.Fatalf("full = %+v, %v", full, err)
	}
	none, _ := s.List(t.Context(), &a2a.ListTasksRequest{HistoryLength: &zero})
	after := c.now.Add(-time.Hour)
	if len(none.Tasks) != 6 || len(none.Tasks[0].History) != 0 {
		t.Fatalf("none = %+v", none)
	}
	if recent, _ := s.List(t.Context(), &a2a.ListTasksRequest{StatusTimestampAfter: &after}); len(recent.Tasks) != 6 {
		t.Fatalf("tasks without a status timestamp are kept: %+v", recent)
	}
	for name, req := range map[string]*a2a.ListTasksRequest{
		"page size 0 is the default, 101 is too many": {PageSize: 101},
		"negative page size":                          {PageSize: -1},
		"token not base64":                            {PageToken: "%%%"},
		"token without a cursor":                      {PageToken: "bm8tY3Vyc29y"},
	} {
		if _, err := s.List(t.Context(), req); !errors.Is(err, a2a.ErrInvalidRequest) {
			t.Errorf("%s: %v", name, err)
		}
	}
}

func TestTasksIsolateOwners(t *testing.T) {
	c := &clock{now: time.Unix(1795158600, 0)}
	s := NewTasks(10, time.Hour, c.Now)
	ctxA := auth.WithCaller(t.Context(), auth.Caller{Subject: "sub-a"})
	ctxB := auth.WithCaller(t.Context(), auth.Caller{Subject: "sub-b"})

	if _, err := s.Create(ctxA, newTask("ta", a2a.TaskStateWorking)); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Create(ctxB, newTask("tb", a2a.TaskStateWorking)); err != nil {
		t.Fatal(err)
	}
	gotA, err := s.Get(ctxA, "ta")
	if err != nil || gotA.User != "sub-a" {
		t.Fatalf("get own = %+v, %v", gotA, err)
	}
	if _, err := s.Get(ctxB, "ta"); !errors.Is(err, a2a.ErrTaskNotFound) {
		t.Fatalf("cross get = %v, want ErrTaskNotFound", err)
	}
	if _, err := s.Update(ctxB, &taskstore.UpdateRequest{Task: newTask("ta", a2a.TaskStateCompleted), PrevVersion: 1}); !errors.Is(err, a2a.ErrTaskNotFound) {
		t.Fatalf("cross update = %v, want ErrTaskNotFound", err)
	}
	listA, err := s.List(ctxA, &a2a.ListTasksRequest{})
	if err != nil || len(listA.Tasks) != 1 || listA.Tasks[0].ID != "ta" {
		t.Fatalf("listA = %+v, %v", listA, err)
	}

	// Auth-required task store fails closed when no verified caller is in context.
	strict := NewTasksWithAuth(10, time.Hour, c.Now, true)
	if _, err := strict.Create(t.Context(), newTask("t-noauth", a2a.TaskStateWorking)); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("strict unauth create = %v, want ErrUnauthenticated", err)
	}
	if _, err := strict.Create(ctxA, newTask("t-auth", a2a.TaskStateWorking)); err != nil {
		t.Fatal(err)
	}
	if _, err := strict.Get(t.Context(), "t-auth"); !errors.Is(err, a2a.ErrTaskNotFound) {
		t.Fatalf("strict unauth get = %v, want ErrTaskNotFound", err)
	}
	if _, err := strict.Update(t.Context(), &taskstore.UpdateRequest{Task: newTask("t-auth", a2a.TaskStateCompleted), PrevVersion: 1}); !errors.Is(err, a2a.ErrTaskNotFound) {
		t.Fatalf("strict unauth update = %v, want ErrTaskNotFound", err)
	}
	if _, err := strict.List(t.Context(), &a2a.ListTasksRequest{}); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("strict unauth list = %v, want ErrUnauthenticated", err)
	}
}
