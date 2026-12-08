package telemetry

import (
	"context"
	"fmt"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/trace"
)

// redisotel records server error text by default. Redis errors may echo command
// arguments; retain error type/status while excluding that text before the SDK.
// Everything else, including the Redis hook's invocation and return, is unchanged.
type redisProvider struct{ trace.TracerProvider }

func (p redisProvider) Tracer(name string, options ...trace.TracerOption) trace.Tracer {
	return redisTracer{p.TracerProvider.Tracer(name, options...)}
}

type redisTracer struct{ trace.Tracer }

func (t redisTracer) Start(ctx context.Context, name string, options ...trace.SpanStartOption) (context.Context, trace.Span) {
	ctx, span := t.Tracer.Start(ctx, name, options...)
	safe := redisSpan{span}
	return trace.ContextWithSpan(ctx, safe), safe
}

type redisSpan struct{ trace.Span }

func (s redisSpan) RecordError(err error, options ...trace.EventOption) {
	if err != nil {
		s.Span.AddEvent("exception", trace.WithAttributes(attribute.String("exception.type", fmt.Sprintf("%T", err))))
	}
}
func (s redisSpan) SetStatus(code codes.Code, _ string) { s.Span.SetStatus(code, "") }
