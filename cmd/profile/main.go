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
	"t2i/internal/profiles"
	"t2i/internal/runner"
	"t2i/internal/tasks"
	"t2i/internal/telemetry"
)

func run() error {
	cfg, err := config.LoadProfile()
	if err != nil {
		return err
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
	store := &tasks.Store{DB: db}
	app, err := profiles.New(store, cfg.Directory, cfg.WorkerToken, cfg.ReadToken, cfg.Assets)
	if err != nil {
		return err
	}
	stopMaintenance := runner.Start(context.Background(), 5*time.Second, func(ctx context.Context) error {
		err := app.Maintain(ctx)
		if err != nil && ctx.Err() == nil {
			slog.Warn("Profile maintenance failed", "error.type", fmt.Sprintf("%T", err))
		}
		return err
	})
	defer stopMaintenance()
	srv := &http.Server{Addr: cfg.Listen, Handler: app.Routes(),
		ReadHeaderTimeout: 4 * time.Second, ReadTimeout: 18 * time.Second,
		WriteTimeout: 25 * time.Second, IdleTimeout: 45 * time.Second, MaxHeaderBytes: 16 << 10}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	result := make(chan error, 1)
	go func() { result <- srv.ListenAndServe() }()
	slog.Info("Profile service started", "address", srv.Addr)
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
		slog.Error("Profile service stopped", "error.type", fmt.Sprintf("%T", err), "reason", config.StartupReason(err))
		os.Exit(1)
	}
}
