package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/redis/go-redis/v9"
	"t2i/internal/config"
	"t2i/internal/httpapi"
	"t2i/internal/runner"
	"t2i/internal/storage"
	"t2i/internal/tasks"
	"t2i/internal/telemetry"
)

func run() error {
	cfg, err := config.Load()
	if err != nil {
		return config.InputError{Reason: err.Error()}
	}
	observability := telemetry.Start(context.Background())
	defer func() {
		ctx, cancel := context.WithTimeout(context.Background(), telemetry.ShutdownTimeout)
		defer cancel()
		_ = observability.Shutdown(ctx)
	}()
	options, err := redis.ParseURL(cfg.RedisURL)
	if err != nil {
		return config.InputError{Reason: "invalid REDIS_URL"}
	}
	db := redis.NewClient(options)
	defer db.Close()
	observability.InstrumentRedis(db)
	store := &tasks.Store{DB: db, Groups: cfg.Groups, QueueTimeout: cfg.QueueTimeout, Retention: cfg.Retention, MaxActive: cfg.MaxActive}
	startup, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	err = store.Initialize(startup)
	cancel()
	if err != nil {
		return err
	}
	files, err := storage.New(cfg.DataDir)
	if err != nil {
		return err
	}
	app := &httpapi.Server{Config: cfg, Store: store, Files: files}
	stopMaintenance := runner.Start(context.Background(), cfg.CleanupInterval, app.Maintain)
	defer stopMaintenance()
	srv := &http.Server{Addr: cfg.Listen, Handler: app.Routes(), ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 2 * time.Minute, WriteTimeout: 3 * time.Minute, IdleTimeout: 60 * time.Second}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	result := make(chan error, 1)
	go func() { result <- srv.ListenAndServe() }()
	slog.Info("API started", "address", cfg.Listen)
	select {
	case err = <-result:
		if !errors.Is(err, http.ErrServerClosed) {
			return err
		}
		return nil
	case <-ctx.Done():
	}
	shutdown, finish := context.WithTimeout(context.Background(), 15*time.Second)
	defer finish()
	if err = srv.Shutdown(shutdown); err != nil {
		_ = srv.Close()
		return err
	}
	return nil
}
func main() {
	slog.SetDefault(slog.New(slog.NewJSONHandler(os.Stdout, nil)))
	if err := run(); err != nil {
		slog.Error("API stopped", "error.type", fmt.Sprintf("%T", err), "reason", config.StartupReason(err))
		os.Exit(1)
	}
}
