package tasks

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"
	"strconv"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"
	"t2i/contracts"
	"t2i/internal/config"
)

const ConsumerGroup = "workers"

func QueueKey(group string) string { return "queue:tasks:" + group }

var ErrLimited = errors.New("active task limit reached")

type Task struct {
	ID              string          `json:"task_id"`
	Owner           string          `json:"-"`
	Prompt          string          `json:"prompt"`
	Status          string          `json:"status"`
	Stage           string          `json:"stage"`
	Group           string          `json:"group_id"`
	Worker          string          `json:"-"`
	Message         string          `json:"-"`
	Progress        int             `json:"progress"`
	Created         int64           `json:"created_ms"`
	Started         int64           `json:"started_ms,omitempty"`
	Finished        int64           `json:"finished_ms,omitempty"`
	LeaseUntil      int64           `json:"-"`
	Duration        float64         `json:"duration_seconds,omitempty"`
	Error           string          `json:"error,omitempty"`
	ImageURL        string          `json:"image_url,omitempty"`
	Profile         string          `json:"profile_status,omitempty"`
	ProfileError    string          `json:"-"`
	ProfileMetadata json.RawMessage `json:"-"`
}

type Store struct {
	DB                      *redis.Client
	Groups                  []string
	QueueTimeout, Retention time.Duration
	MaxActive               int
}

func ID() string {
	b := make([]byte, 16)
	if _, err := rand.Read(b); err != nil {
		panic(err)
	}
	return hex.EncodeToString(b)
}
func ValidID(id string) bool {
	if len(id) != 32 || id != strings.ToLower(id) {
		return false
	}
	_, err := hex.DecodeString(id)
	return err == nil
}
func Script(name string) *redis.Script {
	body, err := contracts.Scripts.ReadFile(name + ".lua")
	if err != nil {
		panic(err)
	}
	return redis.NewScript(string(body))
}

func (s *Store) Initialize(ctx context.Context) error {
	for _, group := range s.Groups {
		if !config.ValidGroup(group) {
			return fmt.Errorf("invalid execution group")
		}
		kind, err := s.DB.Type(ctx, "tasks:"+group).Result()
		if err != nil {
			return err
		}
		legacy := kind == "stream"
		if legacy && group == "dead" {
			legacy = false
			groups, err := s.DB.XInfoGroups(ctx, "tasks:dead").Result()
			if err != nil {
				return err
			}
			for _, existing := range groups {
				if existing.Name == ConsumerGroup {
					legacy = true
				}
			}
		}
		if legacy {
			return fmt.Errorf("legacy queue detected; stop writers and run make migrate-queues (reserved-key conflicts require manual recovery)")
		}
		err = s.DB.XGroupCreateMkStream(ctx, QueueKey(group), ConsumerGroup, "0").Err()
		if err != nil && !strings.Contains(err.Error(), "BUSYGROUP") {
			return err
		}
	}
	return nil
}
func (s *Store) Create(ctx context.Context, owner, prompt string) (task Task, err error) {
	return s.CreateWithProfile(ctx, owner, prompt, false)
}

func (s *Store) CreateWithProfile(ctx context.Context, owner, prompt string, profile bool) (task Task, err error) {
	ctx, span := otel.Tracer("t2i/tasks", trace.WithInstrumentationVersion("1.0.0")).Start(ctx, "tasks publish", trace.WithSpanKind(trace.SpanKindProducer), trace.WithAttributes(attribute.String("messaging.system", "redis"), attribute.String("messaging.operation.type", "send"), attribute.String("messaging.operation.name", "publish")))
	defer span.End()
	defer func() {
		if err != nil && !errors.Is(err, ErrLimited) {
			span.SetStatus(codes.Error, "publish failed")
		}
	}()
	carrier := propagation.MapCarrier{}
	otel.GetTextMapPropagator().Inject(ctx, carrier)
	envelope, _ := json.Marshal(carrier) // MapCarrier contains only strings.
	id := ID()
	created := time.Now().UnixMilli()
	args := []any{id, owner, prompt, created, s.QueueTimeout.Milliseconds(), s.Retention.Milliseconds(), s.MaxActive}
	for _, g := range s.Groups {
		args = append(args, g)
	}
	if profile {
		args = append(args, "profile=true")
		task.Profile = "queued"
	}
	args = append(args, string(envelope))
	result, err := Script("create").Run(ctx, s.DB, []string{"task:" + id, "history:" + owner, "tasks:active", "tasks:expiry", "dispatch:counter", "owner-active:" + owner}, args...).StringSlice()
	if err != nil {
		return Task{}, err
	}
	if result[0] == "limited" {
		return Task{}, ErrLimited
	}
	span.SetAttributes(attribute.String("messaging.destination.name", QueueKey(result[1])), attribute.String("messaging.message.id", result[2]))
	return Task{ID: id, Owner: owner, Prompt: prompt, Created: created, Status: "queued", Stage: "queued", Group: result[1], Message: result[2], Profile: task.Profile}, nil
}
func (s *Store) Get(ctx context.Context, id string) (Task, error) {
	return s.get(ctx, id, true)
}

func (s *Store) get(ctx context.Context, id string, details bool) (Task, error) {
	fields := []string{"task_id", "owner", "prompt", "status", "stage", "group_id", "worker_id", "message_id",
		"progress", "created_ms", "started_ms", "finished_ms", "lease_until_ms", "duration_seconds", "error", "image_ready", "profile_status"}
	if details {
		fields = append(fields, "profile_error", "profile_metadata")
	}
	values, err := s.DB.HMGet(ctx, "task:"+id, fields...).Result()
	if err != nil {
		return Task{}, err
	}
	m := make(map[string]string, len(fields))
	for i, field := range fields {
		m[field], _ = values[i].(string)
	}
	if m["task_id"] == "" {
		return Task{}, redis.Nil
	}
	number := func(key string) int64 { n, _ := strconv.ParseInt(m[key], 10, 64); return n }
	duration, _ := strconv.ParseFloat(m["duration_seconds"], 64)
	t := Task{ID: m["task_id"], Owner: m["owner"], Prompt: m["prompt"], Status: m["status"], Stage: m["stage"], Group: m["group_id"], Worker: m["worker_id"], Message: m["message_id"], Progress: int(number("progress")), Created: number("created_ms"), Started: number("started_ms"), Finished: number("finished_ms"), LeaseUntil: number("lease_until_ms"), Duration: duration, Error: m["error"]}
	if m["image_ready"] == "true" {
		t.ImageURL = "/api/tasks/" + id + "/image"
	}
	t.Profile, t.ProfileError = m["profile_status"], m["profile_error"]
	if metadata := json.RawMessage(m["profile_metadata"]); json.Valid(metadata) {
		t.ProfileMetadata = metadata
	}
	return t, nil
}
func (s *Store) History(ctx context.Context, owner string) ([]Task, error) {
	ids, err := s.DB.ZRevRange(ctx, "history:"+owner, 0, 99).Result()
	if err != nil {
		return nil, err
	}
	out := []Task{}
	for _, id := range ids {
		t, e := s.get(ctx, id, false)
		if e == redis.Nil {
			continue
		}
		if e != nil {
			return nil, e
		}
		if t.Owner == owner && t.Status != "deleting" {
			out = append(out, t)
		}
	}
	return out, nil
}
func (s *Store) Delete(ctx context.Context, id, owner string) (int, error) {
	return Script("delete").Run(ctx, s.DB, []string{"task:" + id, "tasks:active", "tasks:cleanup", "tasks:expiry"}, id, owner, time.Now().UnixMilli()).Int()
}
func (s *Store) Ack(ctx context.Context, t Task) error {
	if t.Message == "" {
		return nil
	}
	return Script("ack").Run(ctx, s.DB, []string{"task:" + t.ID, QueueKey(t.Group)}, ConsumerGroup, t.Message).Err()
}
func (s *Store) Due(ctx context.Context, key string) ([]string, error) {
	return s.DB.ZRangeByScore(ctx, key, &redis.ZRangeBy{Min: "-inf", Max: fmt.Sprint(time.Now().UnixMilli()), Count: 100}).Result()
}
func (s *Store) Timeout(ctx context.Context, id string) error {
	return Script("timeout").Run(ctx, s.DB, []string{"task:" + id, "tasks:active"}, id, time.Now().UnixMilli()).Err()
}
func (s *Store) Purge(ctx context.Context, id string) error {
	return Script("purge").Run(ctx, s.DB, []string{"task:" + id, "tasks:expiry", "tasks:cleanup"}, id).Err()
}
func (s *Store) CommitImage(ctx context.Context, id, worker string) (bool, error) {
	n, err := Script("image").Run(ctx, s.DB, []string{"task:" + id}, worker, time.Now().UnixMilli()).Int()
	return n == 1, err
}
