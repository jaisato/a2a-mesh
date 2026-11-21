package server

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/gob"
	"errors"
	"fmt"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/a2aproject/a2a-go/v2/a2a"
	"github.com/a2aproject/a2a-go/v2/a2asrv/taskstore"

	"github.com/jaisato/a2a-mesh/services/ops-agent/internal/auth"
)

// The default bound of the A2A task store (MESH_A2A_MAX_TASKS, MESH_A2A_TASK_TTL).
const (
	DefaultMaxTasks = 1000
	DefaultTaskTTL  = time.Hour
)

// anonymousOwner is used only when authentication is explicitly disabled (local/test conformance).
const anonymousOwner = "anonymous"

// ErrTaskStoreFull: max tasks are still running, so a new one is refused rather than growing.
var ErrTaskStoreFull = errors.New("task store full")

// ErrUnauthenticated is returned by Tasks when authRequired is enabled and no verified caller is
// present in the context.
var ErrUnauthenticated = errors.New("unauthenticated")

// Tasks is a bounded in-memory taskstore.Store with per-caller ownership isolation: every task is
// bound to the authenticated caller's subject on Create and only that owner can Get, Update or
// List it. Terminal tasks older than ttl, then the oldest terminal tasks beyond max, are evicted.
type Tasks struct {
	mu           sync.Mutex
	max          int
	ttl          time.Duration
	now          func() time.Time
	authRequired bool
	tasks        map[a2a.TaskID]*storedTask
}

type storedTask struct {
	task    *a2a.Task
	owner   string
	version taskstore.TaskVersion
	updated time.Time
}

var _ taskstore.Store = (*Tasks)(nil)

// NewTasks bounds the store to max tasks, terminal ones kept at most ttl after their last update.
// Unauthenticated contexts fall back to anonymousOwner (for unit tests and TCK conformance).
func NewTasks(max int, ttl time.Duration, now func() time.Time) *Tasks {
	return NewTasksWithAuth(max, ttl, now, false)
}

// NewTasksWithAuth constructs Tasks and, when authRequired is true, fails closed whenever no
// verified OAuth2 caller is attached to the request context.
func NewTasksWithAuth(max int, ttl time.Duration, now func() time.Time, authRequired bool) *Tasks {
	return &Tasks{max: max, ttl: ttl, now: now, authRequired: authRequired, tasks: map[a2a.TaskID]*storedTask{}}
}

func (s *Tasks) callerOwner(ctx context.Context) (string, bool) {
	if caller, ok := auth.CallerFrom(ctx); ok && caller.Subject != "" {
		return caller.Subject, true
	}
	if s.authRequired {
		return "", false
	}
	return anonymousOwner, true
}

// clone deep-copies a task as the SDK's stores do (gob; a2a registers its part types).
func clone(task *a2a.Task) (*a2a.Task, error) {
	var buf bytes.Buffer
	if err := gob.NewEncoder(&buf).Encode(task); err != nil {
		return nil, err
	}
	var out a2a.Task
	if err := gob.NewDecoder(&buf).Decode(&out); err != nil {
		return nil, err
	}
	return &out, nil
}

// Create implements taskstore.Store.
func (s *Tasks) Create(ctx context.Context, task *a2a.Task) (taskstore.TaskVersion, error) {
	owner, ok := s.callerOwner(ctx)
	if !ok {
		return taskstore.TaskVersionMissing, ErrUnauthenticated
	}
	copied, err := clone(task)
	if err != nil {
		return taskstore.TaskVersionMissing, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.tasks[task.ID] != nil {
		return taskstore.TaskVersionMissing, taskstore.ErrTaskAlreadyExists
	}
	now := s.now()
	s.evict(now)
	if len(s.tasks) >= s.max {
		return taskstore.TaskVersionMissing, ErrTaskStoreFull
	}
	s.tasks[task.ID] = &storedTask{task: copied, owner: owner, version: 1, updated: now}
	return 1, nil
}

func (s *Tasks) evict(now time.Time) {
	var terminal []a2a.TaskID
	for id, stored := range s.tasks {
		if !stored.task.Status.State.Terminal() {
			continue
		}
		if now.Sub(stored.updated) > s.ttl {
			delete(s.tasks, id)
		} else {
			terminal = append(terminal, id)
		}
	}
	slices.SortFunc(terminal, func(a, b a2a.TaskID) int { return s.tasks[a].updated.Compare(s.tasks[b].updated) })
	for _, id := range terminal {
		if len(s.tasks) < s.max {
			return
		}
		delete(s.tasks, id)
	}
}

// Update implements taskstore.Store, preserving task ownership and optimistic concurrency.
func (s *Tasks) Update(ctx context.Context, req *taskstore.UpdateRequest) (taskstore.TaskVersion, error) {
	owner, ok := s.callerOwner(ctx)
	if !ok {
		return taskstore.TaskVersionMissing, a2a.ErrTaskNotFound
	}
	copied, err := clone(req.Task)
	if err != nil {
		return taskstore.TaskVersionMissing, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	stored := s.tasks[req.Task.ID]
	if stored == nil || stored.owner != owner {
		return taskstore.TaskVersionMissing, a2a.ErrTaskNotFound
	}
	if req.PrevVersion != taskstore.TaskVersionMissing && stored.version != req.PrevVersion {
		return taskstore.TaskVersionMissing, taskstore.ErrConcurrentModification
	}
	s.tasks[req.Task.ID] = &storedTask{task: copied, owner: stored.owner, version: stored.version + 1, updated: s.now()}
	return stored.version + 1, nil
}

// Get implements taskstore.Store, returning ErrTaskNotFound when the caller does not own id.
func (s *Tasks) Get(ctx context.Context, id a2a.TaskID) (*taskstore.StoredTask, error) {
	owner, ok := s.callerOwner(ctx)
	if !ok {
		return nil, a2a.ErrTaskNotFound
	}
	s.mu.Lock()
	stored := s.tasks[id]
	s.mu.Unlock()
	if stored == nil || stored.owner != owner {
		return nil, a2a.ErrTaskNotFound
	}
	task, err := clone(stored.task)
	if err != nil {
		return nil, err
	}
	return &taskstore.StoredTask{Task: task, Version: stored.version, User: stored.owner}, nil
}

// List implements taskstore.Store, returning only tasks owned by the caller in ctx.
func (s *Tasks) List(ctx context.Context, req *a2a.ListTasksRequest) (*a2a.ListTasksResponse, error) {
	owner, ok := s.callerOwner(ctx)
	if !ok {
		return nil, ErrUnauthenticated
	}
	pageSize := req.PageSize
	if pageSize == 0 {
		pageSize = 50
	} else if pageSize < 1 || pageSize > 100 {
		return nil, fmt.Errorf("page size must be between 1 and 100: %w", a2a.ErrInvalidRequest)
	}
	s.mu.Lock()
	var found []*storedTask
	for _, stored := range s.tasks {
		if stored.owner != owner {
			continue
		}
		task := stored.task
		if (req.ContextID != "" && task.ContextID != req.ContextID) ||
			(req.Status != a2a.TaskStateUnspecified && task.Status.State != req.Status) ||
			(req.StatusTimestampAfter != nil && task.Status.Timestamp != nil && task.Status.Timestamp.Before(*req.StatusTimestampAfter)) {
			continue
		}
		found = append(found, stored)
	}
	s.mu.Unlock()
	// Newest update first, then task id descending: the order the page token is a cursor into.
	slices.SortFunc(found, func(a, b *storedTask) int {
		if c := b.updated.Compare(a.updated); c != 0 {
			return c
		}
		return strings.Compare(string(b.task.ID), string(a.task.ID))
	})
	total := len(found)
	if req.PageToken != "" {
		after, id, err := decodePageToken(req.PageToken)
		if err != nil {
			return nil, err
		}
		found = found[sort.Search(len(found), func(i int) bool { // the first task past the cursor
			c := found[i].updated.Compare(after)
			return c < 0 || (c == 0 && found[i].task.ID < id)
		}):]
	}
	next := ""
	if len(found) > pageSize {
		last := found[pageSize-1]
		next = base64.URLEncoding.EncodeToString([]byte(last.updated.Format(time.RFC3339Nano) + "_" + string(last.task.ID)))
		found = found[:pageSize]
	}
	history := 100
	if req.HistoryLength != nil {
		history = max(*req.HistoryLength, 0)
	}
	tasks := make([]*a2a.Task, 0, len(found))
	for _, stored := range found {
		task, err := clone(stored.task)
		if err != nil {
			return nil, err
		}
		task.History = task.History[len(task.History)-min(history, len(task.History)):]
		if !req.IncludeArtifacts {
			task.Artifacts = nil
		}
		tasks = append(tasks, task)
	}
	return &a2a.ListTasksResponse{Tasks: tasks, TotalSize: total, PageSize: pageSize, NextPageToken: next}, nil
}

func decodePageToken(token string) (time.Time, a2a.TaskID, error) {
	decoded, err := base64.URLEncoding.DecodeString(token)
	if err != nil {
		return time.Time{}, "", a2a.ErrInvalidRequest
	}
	stamp, id, ok := strings.Cut(string(decoded), "_")
	updated, err := time.Parse(time.RFC3339Nano, stamp)
	if !ok || err != nil {
		return time.Time{}, "", a2a.ErrInvalidRequest
	}
	return updated, a2a.TaskID(id), nil
}
