package telemetry_test

import (
	"context"
	metricsvc "go.opentelemetry.io/proto/otlp/collector/metrics/v1"
	tracesvc "go.opentelemetry.io/proto/otlp/collector/trace/v1"
	"google.golang.org/grpc"
	"net"
	"sync/atomic"
	"t2i/internal/telemetry"
	"testing"
)

type traceReceiver struct {
	tracesvc.UnimplementedTraceServiceServer
	received atomic.Int64
}

func (r *traceReceiver) Export(ctx context.Context, data *tracesvc.ExportTraceServiceRequest) (*tracesvc.ExportTraceServiceResponse, error) {
	for _, rs := range data.ResourceSpans {
		for _, scope := range rs.ScopeSpans {
			r.received.Add(int64(len(scope.Spans)))
		}
	}
	return &tracesvc.ExportTraceServiceResponse{}, nil
}

type metricReceiver struct {
	metricsvc.UnimplementedMetricsServiceServer
	received atomic.Int64
}

func (r *metricReceiver) Export(ctx context.Context, data *metricsvc.ExportMetricsServiceRequest) (*metricsvc.ExportMetricsServiceResponse, error) {
	for _, rs := range data.ResourceMetrics {
		for _, scope := range rs.ScopeMetrics {
			r.received.Add(int64(len(scope.Metrics)))
		}
	}
	return &metricsvc.ExportMetricsServiceResponse{}, nil
}
func TestGRPCStandardServicesReceiveTracesAndMetrics(t *testing.T) {
	isolate(t)
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server := grpc.NewServer()
	traces := new(traceReceiver)
	metrics := new(metricReceiver)
	tracesvc.RegisterTraceServiceServer(server, traces)
	metricsvc.RegisterMetricsServiceServer(server, metrics)
	go func() { _ = server.Serve(listener) }()
	defer server.Stop()
	t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://"+listener.Addr().String())
	t.Setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")
	t.Setenv("OTEL_EXPORTER_OTLP_TIMEOUT", "1000")
	t.Setenv("OTEL_TRACES_SAMPLER", "always_on")
	r := telemetry.Start(context.Background())
	_, h := app(t, r)
	request(t, h, "GET", "/api/me", "", "", parent, 401)
	shutdown(t, r)
	if traces.received.Load() == 0 || metrics.received.Load() == 0 {
		t.Fatal("gRPC service did not receive both signals")
	}
}
