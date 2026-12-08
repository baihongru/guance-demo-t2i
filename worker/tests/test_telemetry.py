"""Check actual OTLP payloads against an isolated HTTP/protobuf receiver."""
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

from t2i_worker.executor import Executor
from t2i_worker.observability import carrier, observe


PARENT = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"


def exercise(endpoint):
    from t2i_worker.telemetry import configure_logging, start
    from t2i_worker.upload import ImageClient

    configure_logging()
    sdk = start("group-a", "supervisor")
    store, runner = Mock(), Mock()
    store.stream = "queue:tasks:group-a"
    store.settings.lease_ms = 3000
    store.settings.execution_timeout_ms = 5000
    store.settings.steps = 1
    store.get.return_value = {"prompt": "must-not-be-in-telemetry"}
    message = {"task_id": "f" * 32, "otel_context": json.dumps({"traceparent": PARENT})}

    def run(task_id, values, supervise):
        # The actual child uses the same carrier on the other side of the pipe.
        assert "traceparent" in carrier() or os.environ.get("OTEL_SDK_DISABLED") == "true"
        client = ImageClient(Mock(api_url=endpoint, token="secret-test-token"), "worker-id")
        try:
            client.save(task_id, io.BytesIO(b"image-test-body"))
        finally:
            client.close()

    runner.run.side_effect = run
    executor = Executor(store, runner)
    store.acknowledge.side_effect = [ConnectionError("secret-test-ack-error"), True]
    try:
        executor.execute("1-0", message)
    except ConnectionError:
        pass
    else:
        raise AssertionError("ACK should have raised")
    store.claim.return_value = False
    executor.execute("1-0", message, recovered=True)
    assert runner.run.call_count == store.finish.call_count == 1
    assert store.finish.call_args.args[1] == "succeeded"
    assert store.acknowledge.call_count == 2

    for _ in range(64):
        with observe("queue capacity check"):
            pass
    began = time.monotonic()
    sdk.close(timeout=0.25)
    print("shutdown_elapsed=" + str(time.monotonic() - began))


@unittest.skipUnless(importlib.util.find_spec("opentelemetry.sdk"), "requires Worker SDK")
class TelemetryContractTests(unittest.TestCase):
    def setUp(self):
        self.payloads = []
        self.uploads = []
        self.slow = False
        self.retry_upload = False
        owner = self

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                owner.payloads.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
                if owner.slow:
                    time.sleep(1)
                self.send_response(200)
                self.end_headers()

            def do_PUT(self):
                owner.uploads.append(self.headers.get("traceparent"))
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(503 if owner.retry_upload and len(owner.uploads) == 1 else 204)
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}"

    def exercise(self, **options):
        env = {key: value for key, value in os.environ.items() if not key.startswith("OTEL_")}
        env.update({
            "OTEL_SERVICE_NAME": "t2i-worker",
            "OTEL_RESOURCE_ATTRIBUTES": "k8s.pod.uid=pod-uid,service.version=1.0.0",
            "OTEL_EXPORTER_OTLP_ENDPOINT": self.endpoint,
            "OTEL_EXPORTER_OTLP_TIMEOUT": "0.1",
            "OTEL_BSP_SCHEDULE_DELAY": "20",
            "OTEL_METRIC_EXPORT_INTERVAL": "50",
            "OTEL_BSP_MAX_QUEUE_SIZE": "8",
            "OTEL_BSP_MAX_EXPORT_BATCH_SIZE": "4",
        })
        env.update(options)
        result = subprocess.run(
            [sys.executable, "-c",
             "from test_telemetry import exercise; import sys; exercise(sys.argv[1])", self.endpoint],
            env={**env, "PYTHONPATH": os.pathsep.join(
                [str(Path(__file__).resolve().parent), env.get("PYTHONPATH", "")])},
            text=True, capture_output=True, timeout=8, check=True,
        )
        self.assertNotIn("secret-test", result.stdout + result.stderr)
        elapsed = float(result.stdout.split("shutdown_elapsed=")[1].splitlines()[0])
        self.assertLess(elapsed, 0.7)
        return result.stdout

    def test_message_recovery_upload_privacy_and_metrics(self):
        from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
        self.retry_upload = True
        stdout = self.exercise(OTEL_BSP_MAX_QUEUE_SIZE="128", OTEL_BSP_MAX_EXPORT_BATCH_SIZE="128")
        self.assertIn('"trace_id": "' + "a" * 32 + '"', stdout)
        spans, outcomes, resources = [], [], []
        for path, raw in self.payloads:
            for secret in (b"secret-test", b"must-not-be-in-telemetry", b"image-test-body"):
                self.assertNotIn(secret, raw)
            if path == "/v1/traces":
                for resource in ExportTraceServiceRequest.FromString(raw).resource_spans:
                    resources.append(resource.resource)
                    spans.extend(span for scope in resource.scope_spans for span in scope.spans)
            if path == "/v1/metrics":
                for resource in ExportMetricsServiceRequest.FromString(raw).resource_metrics:
                    resources.append(resource.resource)
                    for scope in resource.scope_metrics:
                        for metric in scope.metrics:
                            if metric.name == "t2i.worker.task.completed":
                                outcomes.extend(metric.sum.data_points)
        self.assertEqual(len(self.uploads), 2)
        uploads = sorted((span for span in spans if span.name.startswith("PUT ")),
                         key=lambda span: span.start_time_unix_nano)
        consumers = [span for span in spans if span.name == "process queue:tasks:group-a"]
        self.assertEqual(len(consumers), 2)
        self.assertTrue(all(span.parent_span_id.hex() == "b" * 16 for span in consumers))
        self.assertEqual(len(uploads), 2)
        self.assertNotEqual(uploads[0].span_id, uploads[1].span_id)
        for attempt, (upload, header) in enumerate(zip(uploads, self.uploads)):
            self.assertEqual(upload.trace_id.hex(), "a" * 32)
            self.assertEqual(upload.parent_span_id, consumers[0].span_id)
            self.assertEqual(header.split("-")[2], upload.span_id.hex())
            attrs = {kv.key: kv.value for kv in upload.attributes}
            self.assertIn("url.template", attrs)
            self.assertNotIn("url.full", attrs)
            self.assertEqual(attrs["http.request.resend_count"].int_value, attempt)
            self.assertEqual(attrs["http.response.status_code"].int_value, (503, 204)[attempt])
        self.assertTrue(outcomes)
        for point in outcomes:
            self.assertEqual(point.as_int, 1)
            self.assertEqual([kv.key for kv in point.attributes], ["t2i.task.outcome"])
        ids = set()
        for resource in resources:
            attrs = {pair.key: pair.value.string_value for pair in resource.attributes}
            self.assertEqual(attrs["k8s.pod.uid"], "pod-uid")
            self.assertEqual(attrs["service.name"], "t2i-worker")
            self.assertEqual(attrs["t2i.worker.role"], "supervisor")
            ids.add(attrs["service.instance.id"])
        self.assertEqual(len(ids), 1)

    def test_disabled_invalid_and_unreachable_export_are_optional(self):
        for options in (
            {"OTEL_SDK_DISABLED": "true"},
            {"OTEL_EXPORTER_OTLP_PROTOCOL": "invalid"},
            {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:1"},
        ):
            with self.subTest(options=options):
                self.exercise(**options)
        self.assertFalse(self.payloads)
        self.assertEqual(len(self.uploads), 3)
        self.assertIsNone(self.uploads[0])

    def test_invalid_propagator_configuration_keeps_worker_available(self):
        stdout = self.exercise(OTEL_PROPAGATORS="secret-test-invalid-propagator")
        self.assertIn("OpenTelemetry propagator configuration invalid", stdout)
        self.assertEqual(len(self.uploads), 1)
        self.assertIn("a" * 32, self.uploads[0])

    def test_bounded_queue_and_shutdown_while_receiver_stalls(self):
        self.slow = True
        stdout = self.exercise(OTEL_EXPORTER_OTLP_TIMEOUT="2", OTEL_BSP_SCHEDULE_DELAY="60000")
        self.assertIn("OpenTelemetry shutdown deadline exceeded", stdout)
        self.assertEqual(len(self.uploads), 1)
