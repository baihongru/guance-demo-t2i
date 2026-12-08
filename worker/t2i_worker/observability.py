"""Application instrumentation using only the OpenTelemetry API."""
from contextlib import contextmanager
import json

from opentelemetry import context, metrics, trace
from opentelemetry.propagators.composite import CompositePropagator

SCOPE = "t2i.worker"
VERSION = "1.0.0"
tracer = trace.get_tracer(SCOPE, VERSION)
meter = metrics.get_meter(SCOPE, VERSION)
completed = meter.create_counter("t2i.worker.task.completed", unit="{task}")
duration = meter.create_histogram("t2i.worker.task.duration", unit="s")
_propagator = CompositePropagator([])


def set_propagator(propagator):
    global _propagator
    _propagator = propagator


def message_context(encoded):
    if isinstance(encoded, str) and len(encoded) <= 1024:
        try:
            fields = json.loads(encoded)
            if isinstance(fields, dict):
                carrier = {key: fields[key] for key in ("traceparent", "tracestate")
                           if isinstance(fields.get(key), str)}
                return _propagator.extract(carrier, context=context.Context())
        except Exception:
            pass
    return context.Context()


def carrier():
    fields = {}
    try:
        _propagator.inject(fields)
    except Exception:
        return {}
    return fields


def mark_error(span, error_type):
    try:
        span.set_attribute("error.type", error_type)
        span.set_status(trace.StatusCode.ERROR)
    except Exception:
        pass


@contextmanager
def observe(name, **options):
    # SDK or processor faults must not replace a business result or exception.
    try:
        scope = tracer.start_as_current_span(
            name, record_exception=False, set_status_on_exception=False, **options
        )
        span = scope.__enter__()
    except Exception:
        yield trace.INVALID_SPAN
        return
    try:
        yield span
    except Exception as error:
        mark_error(span, type(error).__name__)
        raise
    finally:
        try:
            scope.__exit__(None, None, None)
        except Exception:
            pass


def task_completed(status, elapsed):
    attrs = {"t2i.task.outcome": status}
    try:
        completed.add(1, attrs)
        duration.record(elapsed, attrs)
    except Exception:
        pass
