// Package telemetry is the application's SDK assembly point. Business packages
// depend on the OTel API, never on exporters or SDK providers.
package telemetry

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net/url"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/redis/go-redis/extra/redisotel/v9"
	"github.com/redis/go-redis/v9"
	goruntime "go.opentelemetry.io/contrib/instrumentation/runtime"
	"go.opentelemetry.io/otel"
	metricnoop "go.opentelemetry.io/otel/metric/noop"
	"go.opentelemetry.io/otel/propagation"
	sdkmetric "go.opentelemetry.io/otel/sdk/metric"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/trace"
	tracenoop "go.opentelemetry.io/otel/trace/noop"
)

const Scope = "t2i/api"
const InstrumentationVersion = "1.0.0"
const ShutdownTimeout = 5 * time.Second

// Diagnostics bypass the OTel log bridge to prevent recursive export errors.
// Exporter errors can contain URLs, headers or response bodies: never print them.
var diagnostics = slog.New(slog.NewJSONHandler(os.Stderr, nil))
var lastDiagnostic atomic.Int64

func diagnostic(stage string) {
	now := time.Now().Unix()
	old := lastDiagnostic.Load()
	if now-old >= 60 && lastDiagnostic.CompareAndSwap(old, now) {
		diagnostics.Warn("telemetry unavailable", "stage", stage)
	}
}

type Runtime struct {
	trace       *sdktrace.TracerProvider
	metric      *sdkmetric.MeterProvider
	stopProcess func()
	once        sync.Once
	shutdownErr error
}

func env(key, fallback string) string {
	if value := os.Getenv(key); value != "" {
		return value
	}
	return fallback
}

// Validate only unsupported selectors and dangerous endpoint fallbacks. Official
// SDK constructors retain ownership of endpoint paths, headers, TLS, timeouts,
// batching, sampling, aggregation, and their per-signal precedence.
func signalEnabled(signal string) bool {
	selector := env("OTEL_"+signal+"_EXPORTER", "otlp")
	if selector == "none" {
		return false
	}
	if selector != "otlp" {
		diagnostic("exporter selector")
		return false
	}
	protocol := signalProtocol(signal)
	if protocol != "http/protobuf" && protocol != "grpc" {
		diagnostic("unsupported OTLP protocol")
		return false
	}
	endpoint := env("OTEL_EXPORTER_OTLP_"+signal+"_ENDPOINT", os.Getenv("OTEL_EXPORTER_OTLP_ENDPOINT"))
	if endpoint != "" {
		u, err := url.Parse(endpoint)
		if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" || u.User != nil || u.Fragment != "" || u.RawQuery != "" {
			diagnostic("invalid OTLP endpoint")
			return false
		}
	}
	return validTLS(signal)
}

// Start is called once by the API entry point, before constructing any clients.
// A failed optional signal remains disabled; other signals and business continue.
func Start(ctx context.Context) *Runtime {
	r := &Runtime{}
	otel.SetErrorHandler(otel.ErrorHandlerFunc(func(error) { diagnostic("SDK/export") }))
	otel.SetTracerProvider(tracenoop.NewTracerProvider())
	otel.SetMeterProvider(metricnoop.NewMeterProvider())
	propagator := propagation.TextMapPropagator(propagation.TraceContext{})
	switch env("OTEL_PROPAGATORS", "tracecontext") {
	case "tracecontext":
	case "none":
		propagator = propagation.NewCompositeTextMapPropagator()
	default:
		diagnostic("unsupported propagator")
	}
	otel.SetTextMapPropagator(propagator)
	slog.SetDefault(slog.New(LogHandler(os.Stdout)))
	if strings.EqualFold(os.Getenv("OTEL_SDK_DISABLED"), "true") {
		slog.Info("telemetry disabled")
		return r
	}
	res, err := resource.New(ctx, resource.WithFromEnv(), resource.WithTelemetrySDK())
	if err == nil {
		res, err = resource.Merge(resource.Default(), res)
	}
	if err != nil {
		diagnostic("resource")
		return r
	}
	if signalEnabled("TRACES") {
		exporter, err := traceExporter(ctx)
		if err != nil {
			diagnostic("trace initialization")
		} else {
			r.trace = sdktrace.NewTracerProvider(sdktrace.WithResource(res), sdktrace.WithBatcher(exporter))
			otel.SetTracerProvider(r.trace)
		}
	}
	if signalEnabled("METRICS") {
		exporter, err := metricExporter(ctx)
		if err != nil {
			diagnostic("metric initialization")
		} else {
			r.metric = sdkmetric.NewMeterProvider(sdkmetric.WithResource(res), sdkmetric.WithReader(sdkmetric.NewPeriodicReader(exporter)))
			otel.SetMeterProvider(r.metric)
			if err := goruntime.Start(goruntime.WithMeterProvider(r.metric)); err != nil {
				diagnostic("runtime instrumentation")
			}
			r.stopProcess, err = processMetrics(r.metric)
			if err != nil {
				diagnostic("process instrumentation")
			}
		}
	}

	slog.Info("telemetry initialized", "traces", r.trace != nil, "metrics", r.metric != nil, "logs", "stdout")
	return r
}

func (r *Runtime) InstrumentRedis(db *redis.Client) {
	if r.trace != nil {
		if err := redisotel.InstrumentTracing(db, redisotel.WithDBStatement(false), redisotel.WithTracerProvider(redisProvider{r.trace})); err != nil {
			diagnostic("Redis tracing")
		}
	}
	if r.metric != nil {
		if err := redisotel.InstrumentMetrics(db, redisotel.WithMeterProvider(r.metric)); err != nil {
			diagnostic("Redis metrics")
		}
	}
}

// All owned providers drain concurrently within one deadline, after HTTP,
// maintenance and Redis have stopped. Shutdown is idempotent.
func (r *Runtime) Shutdown(ctx context.Context) error {
	r.once.Do(func() {
		if r.stopProcess != nil {
			defer r.stopProcess()
		}
		var stops []func(context.Context) error
		if r.trace != nil {
			stops = append(stops, r.trace.Shutdown)
		}
		if r.metric != nil {
			stops = append(stops, r.metric.Shutdown)
		}
		results := make(chan error, len(stops))
		for _, stop := range stops {
			go func(stop func(context.Context) error) { results <- stop(ctx) }(stop)
		}
		for range stops {
			select {
			case err := <-results:
				r.shutdownErr = errors.Join(r.shutdownErr, err)
			case <-ctx.Done():
				r.shutdownErr = errors.Join(r.shutdownErr, ctx.Err())
				return
			}
		}
	})
	if r.shutdownErr != nil {
		diagnostic("shutdown")
	}
	return r.shutdownErr
}

// LogHandler retains the application's single stdout JSON sink. Trace and span
// IDs follow the OTel non-OTLP log correlation convention.
func LogHandler(w io.Writer) slog.Handler { return contextHandler{slog.NewJSONHandler(w, nil)} }

type contextHandler struct{ slog.Handler }

func (h contextHandler) Handle(ctx context.Context, record slog.Record) error {
	if sc := trace.SpanContextFromContext(ctx); sc.IsValid() {
		record.AddAttrs(slog.String("trace_id", sc.TraceID().String()), slog.String("span_id", sc.SpanID().String()))
	}
	return h.Handler.Handle(ctx, record)
}
func (h contextHandler) WithAttrs(attrs []slog.Attr) slog.Handler {
	return contextHandler{h.Handler.WithAttrs(attrs)}
}
func (h contextHandler) WithGroup(name string) slog.Handler {
	return contextHandler{h.Handler.WithGroup(name)}
}
