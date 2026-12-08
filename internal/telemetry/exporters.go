package telemetry

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"go.opentelemetry.io/otel/exporters/otlp/otlpmetric/otlpmetricgrpc"
	"go.opentelemetry.io/otel/exporters/otlp/otlpmetric/otlpmetrichttp"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracegrpc"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
	sdkmetric "go.opentelemetry.io/otel/sdk/metric"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"os"
)

func signalProtocol(signal string) string {
	return env("OTEL_EXPORTER_OTLP_"+signal+"_PROTOCOL", env("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf"))
}
func traceExporter(ctx context.Context) (sdktrace.SpanExporter, error) {
	if signalProtocol("TRACES") == "grpc" {
		return otlptracegrpc.New(ctx)
	}
	return otlptracehttp.New(ctx)
}
func metricExporter(ctx context.Context) (sdkmetric.Exporter, error) {
	if signalProtocol("METRICS") == "grpc" {
		return otlpmetricgrpc.New(ctx)
	}
	return otlpmetrichttp.New(ctx)
}

// Never silently fall back to system trust when an explicitly configured CA or
// client identity cannot be loaded. The SDK owns loading and using valid values.
func validTLS(signal string) bool {
	value := func(suffix string) string {
		return env("OTEL_EXPORTER_OTLP_"+signal+"_"+suffix, os.Getenv("OTEL_EXPORTER_OTLP_"+suffix))
	}
	if path := value("CERTIFICATE"); path != "" {
		data, err := os.ReadFile(path)
		if err != nil || !x509.NewCertPool().AppendCertsFromPEM(data) {
			diagnostic("TLS CA")
			return false
		}
	}
	cert, key := value("CLIENT_CERTIFICATE"), value("CLIENT_KEY")
	if cert != "" || key != "" {
		if _, err := tls.LoadX509KeyPair(cert, key); err != nil {
			diagnostic("TLS client identity")
			return false
		}
	}
	return true
}
