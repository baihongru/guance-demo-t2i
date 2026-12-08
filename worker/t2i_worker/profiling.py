"""CPU collection in the inference child; its supervisor owns the export deadline."""
from contextlib import suppress
import gzip
import json
import logging
import os
from pathlib import Path
import resource
import shutil
import time
from urllib.parse import urlsplit

from opentelemetry import trace
from .observability import carrier, observe

logger = logging.getLogger(__name__)
EXPORT_SECONDS = 24
CAPTURE_SECONDS = 45
CALLS = 2
MAX_RAW = 127 << 20
MAX_GZIP = 24 << 20
UPLOAD_ROUTE = "/internal/profiles/{id}"


def profile_origin(value):
    try:
        parsed = urlsplit(value.rstrip("/"))
        if (parsed.scheme in ("http", "https") and parsed.hostname and not (
            parsed.path or parsed.query or parsed.fragment or parsed.username is not None
        ) and (parsed.port is None or parsed.port > 0) and not any(c.isspace() for c in value)):
            return parsed.geturl()
    except ValueError:
        pass
    return ""


def span_fields(span):
    context = span.get_span_context()
    return (f"{context.trace_id:032x}", f"{context.span_id:016x}") if context.is_valid else ("", "")


class Capture:
    def __init__(self, task_id, worker, settings, directory):
        self.task_id, self.worker, self.settings = task_id, worker, settings
        self.directory = Path(directory)
        self.profiler = None
        self.error = "capture_unavailable"
        self.active = False
        self.metadata = {}
        self.deadline = 0
        self.parent = None

    def begin(self, parent, model, steps, seed):
        try:
            import torch
            from .model import WIDTH, HEIGHT, GUIDANCE_SCALE

            self.parent = trace.set_span_in_context(parent)
            trace_id, span_id = span_fields(parent)
            provider = trace.get_tracer_provider()
            attrs = provider.resource.attributes if hasattr(provider, "resource") else {}
            self.metadata = {
                "task_id": self.task_id,
                "group_id": self.settings.group,
                "worker_id": self.worker,
                "process_id": os.getpid(),
                "service.name": attrs.get("service.name", "t2i-worker"),
                "service.instance.id": attrs.get("service.instance.id", self.directory.name),
                "trace_id": trace_id,
                "pipeline_span_id": span_id,
                "trace_sampled": parent.get_span_context().trace_flags.sampled,
                "model": model.manifest["model"],
                "revision": model.manifest["revision"],
                "steps": steps, "seed": seed, "threads": torch.get_num_threads(),
                "width": WIDTH, "height": HEIGHT, "guidance_scale": GUIDANCE_SCALE,
                "scheduler": type(model.pipe.scheduler).__name__,
                "activity": "CPU",
                "scope": "encode_prompt; scale_model_input to end-of-step callback or error; vae.decode; image_processor.postprocess. Excludes model loading, between-boundary operators, PNG encoding and upload.",
                "max_calls_per_boundary": CALLS,
                "admission_window_seconds": CAPTURE_SECONDS,
                "capture_start_unix_ns": time.time_ns(),
                "boundaries": {},
            }
            parent.set_attribute("t2i.task.id", self.task_id)
            self.activity = torch.profiler.ProfilerActivity.CPU
            profiler = torch.profiler.profile(activities=[self.activity])
            profiler.__enter__()
            self.profiler = profiler
            self.active = True
            self.toggle(False)
            self.deadline = time.monotonic() + CAPTURE_SECONDS
            self.error = ""
        except Exception as error:
            self.error = "capture_start_failed"
            logger.warning("Profile start failed task=%s (%s)", self.task_id, type(error).__name__)

    def toggle(self, enabled):
        self.profiler.toggle_collection_dynamic(enabled, [self.activity])
        self.active = enabled

    def enter(self, name):
        if self.profiler is None or self.error:
            return None
        boundary = self.metadata["boundaries"].setdefault(name, {"calls": 0, "recorded": []})
        boundary["calls"] += 1
        if boundary["calls"] > CALLS or time.monotonic() >= self.deadline:
            return None
        try:
            from torch.profiler import record_function

            self.toggle(True)
            marker = record_function(name + " #" + str(boundary["calls"]))
            marker.__enter__()
            return marker, boundary
        except Exception as error:
            self.error = "capture_start_failed"
            logger.warning("Profile boundary failed task=%s (%s)", self.task_id, type(error).__name__)
            with suppress(Exception):
                self.toggle(False)
            return None

    def leave(self, scope, span, failed):
        if scope is None:
            return
        marker, boundary = scope
        try:
            try:
                marker.__exit__(None, None, None)
            finally:
                self.toggle(False)
            _, span_id = span_fields(span)
            boundary["recorded"].append({"call": boundary["calls"], "span_id": span_id, "failed": failed})
        except Exception:
            self.error = "capture_stop_failed"

    def end(self):
        if self.profiler is None:
            return
        self.metadata["capture_end_unix_ns"] = time.time_ns()
        if self.active:
            try:
                self.toggle(False)
            except Exception:
                self.error = "capture_stop_failed"
        if not self.error and not any(boundary["recorded"] for boundary in self.metadata["boundaries"].values()):
            self.error = "capture_empty"

    def export(self):
        with observe("profile export", context=self.parent, attributes={"t2i.task.id": self.task_id}):
            # Only this child writes files. It has already reported the task result.
            _, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
            limit = MAX_RAW if hard == resource.RLIM_INFINITY else min(MAX_RAW, hard)
            resource.setrlimit(resource.RLIMIT_FSIZE, (limit, hard))
            self.profiler.__exit__(None, None, None)
            raw = self.directory / "trace.json"
            zipped = self.directory / "trace.json.gz"
            self.profiler.export_chrome_trace(str(raw))
            self.profiler = None
            if not 0 < raw.stat().st_size < limit:
                raise ValueError("raw profile size outside limit")
            resource.setrlimit(resource.RLIMIT_FSIZE, (min(MAX_GZIP, limit), hard))
            with raw.open("rb") as source, zipped.open("wb") as output:
                prefix = source.read(4096).lstrip()
                if not prefix.startswith(b"{"):
                    raise ValueError("profiler did not produce Chrome JSON")
                with gzip.GzipFile(fileobj=output, mode="wb", compresslevel=1, mtime=0) as destination:
                    destination.write(b'{"t2i":' + json.dumps(self.metadata, separators=(",", ":")).encode() + b",")
                    destination.write(prefix[1:])
                    shutil.copyfileobj(source, destination)
            raw.unlink()
            if not 0 < zipped.stat().st_size <= MAX_GZIP:
                raise ValueError("compressed profile size outside limit")
            return zipped

    def upload(self, zipped):
        import requests

        origin = urlsplit(self.settings.profile_url)
        with requests.Session() as client:
            client.trust_env = False
            for attempt in range(2):
                try:
                    with observe("PUT " + UPLOAD_ROUTE, kind=trace.SpanKind.CLIENT, context=self.parent,
                                 attributes={"t2i.task.id": self.task_id, "http.request.method": "PUT",
                                             "url.template": UPLOAD_ROUTE, "url.scheme": origin.scheme,
                                             "server.address": origin.hostname, "http.request.resend_count": attempt}) as span:
                        with zipped.open("rb") as body, client.put(
                            self.settings.profile_url + UPLOAD_ROUTE.format(id=self.task_id), data=body,
                            headers={"Authorization": "Bearer " + self.settings.token,
                                     "X-Worker-ID": self.worker, "Content-Type": "application/gzip", **carrier()},
                            timeout=(2, 6), allow_redirects=False,
                        ) as response:
                            span.set_attribute("http.response.status_code", response.status_code)
                            if response.status_code != 204:
                                raise requests.HTTPError("profile upload rejected", response=response)
                    return
                except requests.RequestException as error:
                    status = error.response.status_code if error.response is not None else 0
                    if attempt or status in range(300, 500) and status != 429:
                        raise
