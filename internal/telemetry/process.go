//go:build linux || darwin

package telemetry

import (
	"context"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/metric"
	"golang.org/x/sys/unix"
	"time"
)

// Runtime instrumentation covers Go heap/GC/goroutines. These distinct process
// counters use the OS's cumulative CPU accounting; no process command line,
// environment, user identity or paths are collected.
func processMetrics(provider metric.MeterProvider) (func(), error) {
	meter := provider.Meter(Scope, metric.WithInstrumentationVersion(InstrumentationVersion))
	cpu, err := meter.Float64ObservableCounter("process.cpu.time", metric.WithUnit("s"), metric.WithDescription("CPU time used by the process"))
	if err != nil {
		return nil, err
	}
	uptime, err := meter.Float64ObservableCounter("process.uptime", metric.WithUnit("s"))
	if err != nil {
		return nil, err
	}
	start := time.Now()
	reg, err := meter.RegisterCallback(func(ctx context.Context, o metric.Observer) error {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		var usage unix.Rusage
		if err := unix.Getrusage(unix.RUSAGE_SELF, &usage); err != nil {
			return err
		}
		seconds := func(v unix.Timeval) float64 { return float64(v.Sec) + float64(v.Usec)/1e6 }
		o.ObserveFloat64(cpu, seconds(usage.Utime), metric.WithAttributes(attribute.String("cpu.mode", "user")))
		o.ObserveFloat64(cpu, seconds(usage.Stime), metric.WithAttributes(attribute.String("cpu.mode", "system")))
		o.ObserveFloat64(uptime, time.Since(start).Seconds())
		return nil
	}, cpu, uptime)
	if err != nil {
		return nil, err
	}
	return func() { _ = reg.Unregister() }, nil
}
