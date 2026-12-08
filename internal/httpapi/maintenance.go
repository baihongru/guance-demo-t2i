package httpapi

import (
	"context"
	"fmt"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/trace"
	"log/slog"
	"os"
	"path/filepath"
	"time"

	"github.com/redis/go-redis/v9"
	"t2i/internal/tasks"
)

// Maintain reconciles deadlines and deletion requests without requiring a browser.
func (s *Server) Maintain(ctx context.Context) (result error) {
	ctx, span := otel.Tracer("t2i/maintenance", trace.WithInstrumentationVersion("1.0.0")).Start(ctx, "tasks maintain")
	defer span.End()
	defer func() {
		if result != nil && ctx.Err() == nil {
			span.SetStatus(codes.Error, "maintenance failed")
			slog.ErrorContext(ctx, "maintenance failed", "error.type", "maintenance")
		}
	}()
	ids, err := s.Store.Due(ctx, "tasks:active")
	if err != nil {
		return err
	}
	for _, id := range ids {
		if err = s.Store.Timeout(ctx, id); err != nil {
			return err
		}
		if t, e := s.Store.Get(ctx, id); e == nil {
			if err = s.Store.Ack(ctx, t); err != nil {
				return err
			}
		} else if e != redis.Nil {
			return e
		}
	}
	ids, err = s.Store.Due(ctx, "tasks:expiry")
	if err != nil {
		return err
	}
	for _, id := range ids {
		if _, err = s.Store.Delete(ctx, id, ""); err != nil {
			return err
		}
	}
	ids, err = s.Store.Due(ctx, "tasks:cleanup")
	if err != nil {
		return err
	}
	for _, id := range ids {
		if err = s.cleanTask(ctx, id); err != nil {
			slog.ErrorContext(ctx, "task cleanup failed", "task_id", id, "error.type", "cleanup")
			if e := s.Store.DB.ZAddArgs(ctx, "tasks:cleanup", redis.ZAddArgs{XX: true, Members: []redis.Z{{Score: float64(time.Now().Add(30 * time.Second).UnixMilli()), Member: id}}}).Err(); e != nil {
				return e
			}
		}
	}
	entries, err := os.ReadDir(filepath.Join(s.Files.Root, "staging"))
	if err != nil {
		return err
	}
	for _, entry := range entries {
		if info, e := entry.Info(); e == nil && !entry.IsDir() && time.Since(info.ModTime()) > time.Hour {
			if e = os.Remove(filepath.Join(s.Files.Root, "staging", entry.Name())); e != nil {
				return e
			}
		}
	}
	return nil
}
func (s *Server) cleanTask(ctx context.Context, id string) error {
	if !tasks.ValidID(id) {
		return fmt.Errorf("invalid cleanup identity")
	}
	unlock := s.Files.Lock(id)
	defer unlock()
	t, err := s.Store.Get(ctx, id)
	if err != nil {
		return err
	}
	if t.Status != "deleting" {
		return fmt.Errorf("task is not deleting")
	}
	// Reapply the idempotent intent to repair older pending history entries,
	// even when physical deletion continues to fail. Existing backoff is retained.
	if code, err := s.Store.Delete(ctx, id, t.Owner); err != nil {
		return err
	} else if code != 202 {
		return fmt.Errorf("deletion intent no longer valid")
	}
	if err = s.Files.Remove(id); err != nil {
		return err
	}
	if err = s.Store.Ack(ctx, t); err != nil {
		return err
	}
	return s.Store.Purge(ctx, id)
}
