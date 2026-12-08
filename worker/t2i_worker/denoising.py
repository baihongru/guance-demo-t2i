"""Instance-scoped tracing for the locked Diffusers inference boundaries."""
from contextlib import ExitStack, contextmanager
from functools import wraps
import logging
from time import perf_counter_ns, time_ns

from opentelemetry import trace

from .observability import mark_error, observe, tracer

logger = logging.getLogger(__name__)


@contextmanager
def _wrap_method(instance, name, wrap):
    namespace = vars(instance)
    had_override = name in namespace
    original_override = namespace.get(name)
    setattr(instance, name, wrap(getattr(instance, name)))
    try:
        yield
    finally:
        try:
            if had_override:
                setattr(instance, name, original_override)
            else:
                delattr(instance, name)
        except Exception:
            logger.warning("Could not remove inference instrumentation from %s", name)


class _DenoisingTiming:
    def __init__(self, parent, requested, capture=None):
        self.parent = parent
        self.context = trace.set_span_in_context(parent)
        self.requested = requested
        self.completed = 0
        self.total_ns = 0
        self.started = None
        self.unet_ns = 0
        self.next_index = 0
        self.capture = capture
        self.capture_scope = None

    def scale_input(self, original):
        @wraps(original)
        def scale(*args, **kwargs):
            self.started = (perf_counter_ns(), time_ns())
            self.unet_ns = 0
            if self.capture is not None:
                self.capture_scope = self.capture.enter("model denoise step")
            return original(*args, **kwargs)
        return scale

    def unet_forward(self, original):
        @wraps(original)
        def forward(*args, **kwargs):
            start = perf_counter_ns()
            try:
                return original(*args, **kwargs)
            finally:
                self.unet_ns += perf_counter_ns() - start
        return forward

    def step_end(self, progress):
        @wraps(progress)
        def end(pipe, index, timestep, result):
            self.finish_step(index)
            self.next_index = index + 1
            return progress(pipe, index, timestep, result)
        return end

    def finish_step(self, index, error=None):
        finished = perf_counter_ns()
        if self.started is None:
            return
        start, timestamp = self.started
        self.started = None
        elapsed = finished - start
        if error is None:
            self.completed += 1
            self.total_ns += elapsed
        step = trace.INVALID_SPAN
        try:
            step = tracer.start_span(
                "model denoise step",
                context=self.context,
                start_time=timestamp,
                attributes={
                    "t2i.denoise.step.index": index,
                    "t2i.denoise.unet.duration_ms": self.unet_ns / 1_000_000,
                },
            )
            if error is not None:
                mark_error(step, type(error).__name__)
            step.end(end_time=timestamp + elapsed)
        except Exception:
            pass
        finally:
            if self.capture is not None:
                self.capture.leave(self.capture_scope, step, error is not None)
                self.capture_scope = None

    def phase(self, name):
        def wrap(original):
            @wraps(original)
            def call(*args, **kwargs):
                with observe(name, context=self.context) as span:
                    scope = self.capture.enter(name) if self.capture is not None else None
                    failed = True
                    try:
                        value = original(*args, **kwargs)
                        failed = False
                        return value
                    finally:
                        if self.capture is not None:
                            self.capture.leave(scope, span, failed)
            return call
        return wrap

    def summarize(self):
        try:
            self.parent.set_attributes({
                "t2i.denoise.steps.requested": self.requested,
                "t2i.denoise.steps.completed": self.completed,
                "t2i.denoise.duration_ms": self.total_ns / 1_000_000,
            })
        except Exception:
            pass


@contextmanager
def instrument_denoising(model, capture=None):
    def wrap_generate(original):
        @wraps(original)
        def generate(prompt, steps, seed, progress):
            timing = None
            with ExitStack() as hooks:
                try:
                    parent = trace.get_current_span()
                    if parent.is_recording() or capture is not None:
                        timing = _DenoisingTiming(parent, steps, capture)
                        pipe = model.pipe
                        for instance, method, wrap in (
                            (pipe.scheduler, "scale_model_input", timing.scale_input),
                            (pipe.unet, "forward", timing.unet_forward),
                            (pipe, "encode_prompt", timing.phase("model encode prompt")),
                            (pipe.vae, "decode", timing.phase("model decode latent")),
                            (pipe.image_processor, "postprocess", timing.phase("model postprocess image")),
                        ):
                            hooks.enter_context(_wrap_method(instance, method, wrap))
                        progress = timing.step_end(progress)
                        if capture is not None:
                            capture.begin(parent, model, steps, seed)
                except Exception:
                    hooks.close()
                    timing = None
                    logger.warning("Inference instrumentation unavailable")

                try:
                    return original(prompt, steps, seed, progress)
                except BaseException as error:
                    if timing is not None:
                        timing.finish_step(timing.next_index, error)
                    raise
                finally:
                    if timing is not None:
                        timing.summarize()
                    if capture is not None:
                        capture.end()
        generate._t2i_denoising_instrumented = True
        return generate

    with ExitStack() as hooks:
        try:
            if not getattr(model.generate, "_t2i_denoising_instrumented", False):
                hooks.enter_context(_wrap_method(model, "generate", wrap_generate))
        except Exception:
            logger.warning("Inference instrumentation unavailable")
        yield
