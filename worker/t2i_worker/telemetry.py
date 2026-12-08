"""Per-process startup and shutdown for the worker's optional OTLP SDK."""
import json
import logging
import os
from pathlib import Path
import sys
import threading
import time
from urllib.parse import urlsplit
import uuid

from opentelemetry import metrics, trace
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from .observability import set_propagator
logger = logging.getLogger(__name__)


# The application uses no captured exception text, headers, or command arguments.
# SDK/exporter diagnostics may contain them, so only report the failure class/phase.
class SDKDiagnostics(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.last_report = float("-inf")

    def emit(self, record):
        now = time.monotonic()
        if now - self.last_report >= 60:
            self.last_report = now
            logger.warning("OpenTelemetry SDK reported an internal failure")


class TraceFormatter(logging.Formatter):
    def format(self, record):
        fields = {
            "timestamp": self.formatTime(record),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        span = trace.get_current_span().get_span_context()
        if span.is_valid:
            fields.update(trace_id=f"{span.trace_id:032x}", span_id=f"{span.span_id:016x}")
        return json.dumps(fields, ensure_ascii=False)


def configure_logging():
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(TraceFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[stream])
    sdk = logging.getLogger("opentelemetry")
    sdk.handlers[:] = [SDKDiagnostics()]
    sdk.propagate = False


def _option(signal, name, default=""):
    return (os.environ.get(f"OTEL_EXPORTER_OTLP_{signal}_{name}")
            or os.environ.get(f"OTEL_EXPORTER_OTLP_{name}") or default)


def _exporter(signal, factory):
    if _option(signal, "PROTOCOL", "http/protobuf") != "http/protobuf":
        raise ValueError("unsupported OTLP protocol")
    endpoint = urlsplit(_option(signal, "ENDPOINT", "http://localhost:4318"))
    if endpoint.scheme not in ("http", "https") or not endpoint.hostname or endpoint.username or endpoint.password:
        raise ValueError("invalid OTLP endpoint")
    endpoint.port  # Validate an explicit port before starting an exporter.
    for name in ("CERTIFICATE", "CLIENT_CERTIFICATE", "CLIENT_KEY"):
        path = _option(signal, name)
        if path and not Path(path).is_file():
            raise ValueError("invalid OTLP TLS file")
    return factory()


def _signal(name):
    choice = os.environ.get(f"OTEL_{name}_EXPORTER") or "otlp"
    if choice == "none":
        return False
    if choice != "otlp":
        raise ValueError("unsupported exporter")
    return True


class Telemetry:
    def __init__(self):
        self.providers = []
        self.runtime = None

    def close(self, timeout=2.0):
        if self.runtime:
            try:
                self.runtime.uninstrument()
            except Exception:
                logger.warning("OpenTelemetry runtime instrumentation shutdown failed")
            self.runtime = None
        if not self.providers:
            return

        def shutdown(provider):
            try:
                provider.shutdown()
            except Exception:
                logger.warning("OpenTelemetry provider shutdown failed")

        deadline = time.monotonic() + timeout
        threads = [threading.Thread(target=shutdown, args=(provider,), daemon=True)
                   for provider in self.providers]
        self.providers.clear()
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(max(0, deadline - time.monotonic()))
        if any(thread.is_alive() for thread in threads):
            logger.warning("OpenTelemetry shutdown deadline exceeded")


def start(group, role):
    telemetry = Telemetry()
    mode = os.environ.get("OTEL_PROPAGATORS") or "tracecontext"
    if mode not in {"tracecontext", "none"}:
        logger.warning("OpenTelemetry propagator configuration invalid; using tracecontext")
    disabled = os.environ.get("OTEL_SDK_DISABLED", "").lower() == "true"
    # Use the official W3C propagator directly. Importing the global propagator
    # would resolve arbitrary environment entry points before validation.
    set_propagator(CompositePropagator([]) if disabled or mode == "none"
                   else TraceContextTextMapPropagator())
    if disabled:
        logger.info("OpenTelemetry disabled role=%s group=%s", role, group)
        return telemetry
    try:
        from opentelemetry.sdk.resources import Resource
        resource = Resource.create({
            "service.instance.id": str(uuid.uuid4()),
            "t2i.worker.group": group,
            "t2i.worker.role": role,
        })
    except Exception:
        logger.warning("OpenTelemetry resource initialization failed")
        return telemetry

    traces = metric_export = False
    try:
        if _signal("TRACES"):
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
            provider = TracerProvider(resource=resource, shutdown_on_exit=False)
            exporter = _exporter("TRACES", OTLPSpanExporter)
            try:
                processor = BatchSpanProcessor(exporter)
            except Exception:
                exporter.shutdown()
                raise
            provider.add_span_processor(processor)
            telemetry.providers.append(provider)
            trace.set_tracer_provider(provider)
            traces = True
    except Exception:
        logger.warning("OpenTelemetry traces initialization failed")

    try:
        if _signal("METRICS"):
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
            exporter = _exporter("METRICS", OTLPMetricExporter)
            try:
                reader = PeriodicExportingMetricReader(exporter)
            except Exception:
                exporter.shutdown()
                raise
            # Keep ownership if MeterProvider rejects a metrics setting.
            telemetry.providers.append(reader)
            provider = MeterProvider(resource=resource, metric_readers=[reader], shutdown_on_exit=False)
            telemetry.providers[-1] = provider
            metrics.set_meter_provider(provider)
            metric_export = True
    except Exception:
        logger.warning("OpenTelemetry metrics initialization failed")
    if metric_export:
        try:
            from opentelemetry.instrumentation.system_metrics import SystemMetricsInstrumentor
            telemetry.runtime = SystemMetricsInstrumentor(config={
                "process.cpu.time": ["user", "system"],
                "process.memory.usage": None,
                "process.memory.virtual": None,
                "process.thread.count": None,
                "process.runtime.gc_count": None,
            })
            telemetry.runtime.instrument(meter_provider=provider)
        except Exception:
            logger.warning("OpenTelemetry process metrics instrumentation failed")

    logger.info("OpenTelemetry initialized role=%s group=%s traces=%s metrics=%s instance_id=%s",
                role, group, traces, metric_export, resource.attributes["service.instance.id"])
    return telemetry
