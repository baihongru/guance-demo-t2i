//go:build !linux && !darwin

package telemetry

import "go.opentelemetry.io/otel/metric"

func processMetrics(metric.MeterProvider) (func(), error) { return func() {}, nil }
