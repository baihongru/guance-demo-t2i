package tasks

import (
	"context"
	"fmt"
	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
	"strings"
	"testing"
	"time"
)

func testStore(t *testing.T) *Store {
	t.Helper()
	r := miniredis.RunT(t)
	db := redis.NewClient(&redis.Options{Addr: r.Addr(), Protocol: 2})
	t.Cleanup(func() { db.Close() })
	s := &Store{DB: db, Groups: []string{"group-a", "group-b"}, QueueTimeout: time.Minute, Retention: time.Hour, MaxActive: 2}
	if err := s.Initialize(context.Background()); err != nil {
		t.Fatal(err)
	}
	return s
}
func claim(t *testing.T, s *Store, task Task, worker string) {
	t.Helper()
	n, e := Script("claim").Run(context.Background(), s.DB, []string{"task:" + task.ID, "tasks:active"}, task.ID, worker, time.Now().UnixMilli(), 180000, 900000).Int()
	if e != nil || n != 1 {
		t.Fatal(n, e)
	}
}

func TestTaskLifecycleAndLeaseFencing(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	job, e := s.Create(ctx, "alice", "a red house")
	if e != nil {
		t.Fatal(e)
	}
	worker := strings.Repeat("a", 32)
	claim(t, s, job, worker)
	if code, e := s.Delete(ctx, job.ID, "alice"); e != nil || code != 409 {
		t.Fatal(code, e)
	}
	if ok, e := s.CommitImage(ctx, job.ID, strings.Repeat("b", 32)); e != nil || ok {
		t.Fatal("wrong worker committed image", ok, e)
	}
	if err := s.Ack(ctx, job); err != nil {
		t.Fatal(err)
	}
	if s.DB.XLen(ctx, QueueKey(job.Group)).Val() != 1 {
		t.Fatal("running message lost")
	}
	if ok, e := s.CommitImage(ctx, job.ID, worker); e != nil || !ok {
		t.Fatal(ok, e)
	}
	if n, e := Script("finish").Run(ctx, s.DB, []string{"task:" + job.ID, "tasks:active"}, job.ID, worker, time.Now().UnixMilli(), "succeeded", "", 0.125).Int(); e != nil || n != 1 {
		t.Fatal(n, e)
	}
	got, e := s.Get(ctx, job.ID)
	if e != nil || got.Status != "succeeded" || got.Duration != 0.125 || got.ImageURL == "" {
		t.Fatal(got, e)
	}
	if err := s.Ack(ctx, got); err != nil {
		t.Fatal(err)
	}
	if s.DB.XLen(ctx, QueueKey(job.Group)).Val() != 0 {
		t.Fatal("terminal message retained")
	}
	if s.DB.SCard(ctx, "owner-active:alice").Val() != 0 {
		t.Fatal("active index leaked")
	}
}

func TestQueuedDeletionPreventsClaimAndRetainsCleanupIdentity(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	job, _ := s.Create(ctx, "alice", "a red house")
	if code, _ := s.Delete(ctx, job.ID, "bob"); code != 404 {
		t.Fatal(code)
	}
	if code, e := s.Delete(ctx, job.ID, "alice"); e != nil || code != 202 {
		t.Fatal(code, e)
	}
	if n, e := Script("claim").Run(ctx, s.DB, []string{"task:" + job.ID, "tasks:active"}, job.ID, ID(), time.Now().UnixMilli(), 180000, 900000).Int(); e != nil || n != 0 {
		t.Fatal(n, e)
	}
	history, e := s.History(ctx, "alice")
	if e != nil || len(history) != 0 {
		t.Fatal(history, e)
	}
	if s.DB.Exists(ctx, "task:"+job.ID).Val() != 1 {
		t.Fatal("cleanup identity removed too early")
	}
	if err := s.Ack(ctx, job); err != nil {
		t.Fatal(err)
	}
	if err := s.Purge(ctx, job.ID); err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{"history:alice", "tasks:expiry", "tasks:cleanup", "owner-active:alice", "task:" + job.ID} {
		if s.DB.Exists(ctx, key).Val() != 0 {
			t.Fatal("index leaked", key)
		}
	}
}

func TestTimeoutDoesNotRequirePollingAndCannotBeRevived(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	job, _ := s.Create(ctx, "alice", "a red house")
	worker := ID()
	claim(t, s, job, worker)
	s.DB.HSet(ctx, "task:"+job.ID, "lease_until_ms", 1)
	s.DB.ZAdd(ctx, "tasks:active", redis.Z{Score: 1, Member: job.ID})
	if err := s.Timeout(ctx, job.ID); err != nil {
		t.Fatal(err)
	}
	if n, e := Script("heartbeat").Run(ctx, s.DB, []string{"task:" + job.ID, "tasks:active"}, job.ID, worker, time.Now().UnixMilli(), 180000, "save", 90).Int(); e != nil || n != 0 {
		t.Fatal(n, e)
	}
	if n, e := Script("finish").Run(ctx, s.DB, []string{"task:" + job.ID, "tasks:active"}, job.ID, worker, time.Now().UnixMilli(), "failed", "late", 1).Int(); e != nil || n != 0 {
		t.Fatal(n, e)
	}
	got, _ := s.Get(ctx, job.ID)
	if got.Status != "failed" || got.Finished == 0 {
		t.Fatal(got)
	}
}

func TestAdmissionAndDispatch(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	a, e := s.Create(ctx, "alice", "first task")
	if e != nil {
		t.Fatal(e)
	}
	b, e := s.Create(ctx, "alice", "second task")
	if e != nil {
		t.Fatal(e)
	}
	if a.Group == b.Group {
		t.Fatal("dispatch did not alternate")
	}
	if _, e = s.Create(ctx, "alice", "third task"); e != ErrLimited {
		t.Fatal(e)
	}
	if _, e = s.Delete(ctx, a.ID, "alice"); e != nil {
		t.Fatal(e)
	}
	if _, e = s.Create(ctx, "alice", "replacement task"); e != nil {
		t.Fatal(e)
	}
}

func TestExpiryIndexIsAuthoritativeAndRunningTasksDoNotBlock(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	job, err := s.Create(ctx, "alice", "expiry task")
	if err != nil {
		t.Fatal(err)
	}
	if s.DB.HExists(ctx, "task:"+job.ID, "expires_ms").Val() {
		t.Fatal("redundant expiry field")
	}
	claim(t, s, job, ID())
	s.DB.ZAdd(ctx, "tasks:expiry", redis.Z{Score: 1, Member: job.ID})
	if code, err := s.Delete(ctx, job.ID, ""); err != nil || code != 409 {
		t.Fatal(code, err)
	}
	if due := s.DB.ZScore(ctx, "tasks:expiry", job.ID).Val(); due <= float64(time.Now().UnixMilli()) {
		t.Fatal("running task blocks expiry page")
	}
}

func TestReservedGroupNamesUseSeparateQueues(t *testing.T) {
	s := testStore(t)
	s.Groups = []string{"active", "expiry", "cleanup", "dead"}
	s.MaxActive = 8
	ctx := context.Background()
	if err := s.Initialize(ctx); err != nil {
		t.Fatal(err)
	}
	for _, group := range s.Groups {
		task, err := s.Create(ctx, "alice", "safe namespace")
		if err != nil || task.Group != group {
			t.Fatal(task, err)
		}
		if s.DB.Type(ctx, QueueKey(group)).Val() != "stream" {
			t.Fatal("missing isolated stream")
		}
		for _, key := range []string{"tasks:active", "tasks:expiry"} {
			if s.DB.Type(ctx, key).Val() != "zset" {
				t.Fatal("index overwritten", key)
			}
		}
		if _, err = s.Delete(ctx, task.ID, "alice"); err != nil {
			t.Fatal(err)
		}
	}
	for _, key := range []string{"tasks:cleanup"} {
		if s.DB.Type(ctx, key).Val() != "zset" {
			t.Fatal("index was overwritten", key)
		}
	}
}

type rejectReads struct{}

func (rejectReads) DialHook(next redis.DialHook) redis.DialHook { return next }
func (rejectReads) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}
func (rejectReads) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		if cmd.Name() == "hgetall" || cmd.Name() == "hmget" {
			return fmt.Errorf("read connection unavailable")
		}
		return next(ctx, cmd)
	}
}
func TestCreationSuccessDoesNotDependOnFollowupRead(t *testing.T) {
	s := testStore(t)
	s.DB.AddHook(rejectReads{})
	ctx := context.Background()
	task, err := s.Create(ctx, "alice", "persisted exactly once")
	if err != nil || task.ID == "" || task.Group == "" || task.Message == "" || task.Status != "queued" || task.Created == 0 {
		t.Fatal(task, err)
	}
	if _, err = s.Get(ctx, task.ID); err == nil {
		t.Fatal("test fault did not reject follow-up reads")
	}
	result, err := Script("create").Run(ctx, s.DB, []string{"task:" + task.ID, "history:alice", "tasks:active", "tasks:expiry", "dispatch:counter", "owner-active:alice"}, task.ID, "alice", task.Prompt, task.Created, 60000, 3600000, 8, "group-a", "group-b").StringSlice()
	if err != nil || result[2] != task.Message {
		t.Fatal(result, err)
	}
	if s.DB.XLen(ctx, QueueKey(task.Group)).Val() != 1 || s.DB.SCard(ctx, "owner-active:alice").Val() != 1 {
		t.Fatal("Redis retry created duplicate admission")
	}
}

func TestPendingCleanupCannotHideOlderHistory(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	older, err := s.Create(ctx, "alice", "visible older work")
	if err != nil {
		t.Fatal(err)
	}
	s.DB.ZAdd(ctx, "history:alice", redis.Z{Score: 1, Member: older.ID})
	for i := 0; i < 105; i++ {
		job, err := s.Create(ctx, "alice", "cleanup remains unavailable")
		if err != nil {
			t.Fatal(err)
		}
		owner := "alice"
		if i%2 == 0 {
			owner = ""
		} // retention and explicit deletion use the same contract
		if code, err := s.Delete(ctx, job.ID, owner); err != nil || code != 202 {
			t.Fatal(code, err)
		}
		if s.DB.Exists(ctx, "task:"+job.ID).Val() != 1 {
			t.Fatal("lost cleanup identity")
		}
	}
	history, err := s.History(ctx, "alice")
	if err != nil || len(history) != 1 || history[0].ID != older.ID {
		t.Fatal(history, err)
	}
	if s.DB.ZCard(ctx, "tasks:cleanup").Val() != 105 {
		t.Fatal("lost retry intents")
	}
	if s.DB.ZCard(ctx, "history:alice").Val() != 1 {
		t.Fatal("hidden entries consume history window")
	}
}
