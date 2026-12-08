"""Check inference trace boundaries through the worker's inference entry."""
from contextlib import ExitStack
from importlib.util import find_spec
from time import time_ns
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from opentelemetry import trace

from t2i_worker.denoising import instrument_denoising
from t2i_worker.process import _run_task


class Clock:
    now = 0

    def advance(self, milliseconds):
        self.now += milliseconds * 1_000_000


class Scheduler:
    def __init__(self, clock):
        self.clock = clock

    def scale_model_input(self, latents, timestep):
        self.clock.advance(2)
        return latents

    def step(self, prediction, timestep):
        self.clock.advance(3)
        return prediction


class UNet:
    def __init__(self, clock, failure):
        self.clock = clock
        self.calls = 0
        self.failure = failure

    def forward(self, latents, timestep):
        self.calls += 1
        self.clock.advance((7, 13, 5)[timestep])
        if timestep == 1 and self.failure is not None:
            raise self.failure
        return latents


class Model:
    manifest = {"model": "fixture", "revision": "fixture"}
    modules = ("unet",)

    def __init__(self, clock, failure=None):
        self.clock = clock
        self.latents, self.pixels = object(), object()
        self.image = Mock()
        self.phase_contexts = []
        self.pipe = SimpleNamespace(
            scheduler=Scheduler(clock), unet=UNet(clock, failure),
            encode_prompt=self.phase(self.latents),
            vae=SimpleNamespace(decode=self.phase((self.pixels,))),
            image_processor=SimpleNamespace(postprocess=self.phase([self.image])),
        )

    def phase(self, result):
        def run(*args, **kwargs):
            started = time_ns()
            context = trace.get_current_span().get_span_context()
            self.clock.advance(3)
            self.phase_contexts.append((context, started, time_ns()))
            return result
        return Mock(side_effect=run)

    def generate(self, prompt, steps, seed, progress):
        values = {"latents": self.pipe.encode_prompt(prompt, device="cpu")}
        for index in range(3):
            self.clock.advance(20)  # Work before scale_model_input.
            latents = self.pipe.scheduler.scale_model_input(values["latents"], index)
            prediction = self.pipe.unet.forward(latents, index)
            self.clock.advance(1)  # Guidance between UNet and the scheduler update.
            self.pipe.scheduler.step(prediction, index)
            values = progress(self.pipe, index, index, values)
        pixels = self.pipe.vae.decode(values["latents"], return_dict=False)[0]
        return self.pipe.image_processor.postprocess(pixels, output_type="pil")[0]


@unittest.skipUnless(find_spec("opentelemetry.sdk"), "requires Worker SDK")
class DenoisingTests(unittest.TestCase):
    def setUp(self):
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        provider = TracerProvider(shutdown_on_exit=False)
        self.exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.addCleanup(provider.shutdown)
        self.tracer = provider.get_tracer("test.denoising")
        self.clock = Clock()

    def execute(self, model, step_tracer=None, install_twice=False):
        connection = Mock()
        connection.send.side_effect = lambda _: self.clock.advance(100)
        client = Mock()
        originals = [(instance, name, vars(instance).get(name), name in vars(instance))
                     for instance, name in (
                         (model, "generate"), (model.pipe.scheduler, "scale_model_input"),
                         (model.pipe.unet, "forward"), (model.pipe, "encode_prompt"),
                         (model.pipe.vae, "decode"), (model.pipe.image_processor, "postprocess"),
                     )]
        try:
            with ExitStack() as stack:
                for target, value in {
                    "t2i_worker.observability.tracer": self.tracer,
                    "t2i_worker.denoising.tracer": step_tracer or self.tracer,
                    "t2i_worker.denoising.perf_counter_ns": lambda: self.clock.now,
                    "t2i_worker.denoising.time_ns": lambda: 10**18 + self.clock.now,
                    "t2i_worker.model.DiffusionModel": Mock(return_value=model),
                }.items():
                    stack.enter_context(patch(target, value))
                if install_twice:
                    stack.enter_context(instrument_denoising(model))
                _run_task(SimpleNamespace(steps=2), client, "task", {
                    "prompt": "private prompt", "steps": 2, "seed": 19,
                }, connection)
        finally:
            for instance, name, original, existed in originals:
                self.assertEqual(name in vars(instance), existed)
                if existed:
                    self.assertIs(vars(instance)[name], original)
        self.assertEqual([args.args[0] for args in connection.send.call_args_list if
                          args.args[0][0] == "progress"],
                         [("progress", 45), ("progress", 90), ("progress", 95)])
        client.save.assert_called_once()
        model.image.save.assert_called_once()

    def spans(self):
        spans = self.exporter.get_finished_spans()
        inference = next(span for span in spans if span.name == "pipeline inference")
        rounds = [span for span in spans if span.name == "model denoise step"]
        return inference, rounds

    def test_round_spans_cover_scaling_through_callback_entry(self):
        model = Model(self.clock)
        self.execute(model)
        inference, rounds = self.spans()
        model.pipe.encode_prompt.assert_called_once_with("private prompt", device="cpu")
        model.pipe.vae.decode.assert_called_once_with(model.latents, return_dict=False)
        model.pipe.image_processor.postprocess.assert_called_once_with(model.pixels, output_type="pil")
        spans = {span.name: span for span in self.exporter.get_finished_spans()}
        for name, (context, started, finished) in zip(
            ("model encode prompt", "model decode latent", "model postprocess image"),
            model.phase_contexts, strict=True,
        ):
            self.assertEqual(spans[name].context, context)
            self.assertEqual(spans[name].parent, inference.context)
            self.assertLessEqual(spans[name].start_time, started)
            self.assertLessEqual(finished, spans[name].end_time)
            self.assertFalse(spans[name].attributes)
        self.assertNotEqual(spans["pipeline encode"].parent, inference.context)
        self.assertEqual(inference.attributes["t2i.denoise.steps.requested"], 2)
        self.assertEqual(inference.attributes["t2i.denoise.steps.completed"], 3)
        self.assertEqual(inference.attributes["t2i.denoise.duration_ms"], 43)
        self.assertEqual(len(rounds), 3)
        for index, (span, unet_ms) in enumerate(zip(rounds, (7, 13, 5))):
            self.assertEqual(span.parent, inference.context)
            self.assertEqual(span.attributes["t2i.denoise.step.index"], index)
            self.assertEqual(span.attributes["t2i.denoise.unet.duration_ms"], unet_ms)
            self.assertEqual(span.end_time - span.start_time, (unet_ms + 6) * 1_000_000)
            self.assertNotIn("private prompt", str(span.attributes))

    def test_interrupted_round_does_not_count_and_original_error_survives(self):
        failure = RuntimeError("native inference error containing private prompt")
        model = Model(self.clock, failure)
        with self.assertRaises(RuntimeError) as raised:
            self.execute(model)
        self.assertIs(raised.exception, failure)
        self.assertEqual(model.pipe.unet.calls, 2)
        inference, rounds = self.spans()
        self.assertEqual(inference.attributes["t2i.denoise.steps.completed"], 1)
        self.assertEqual(inference.attributes["t2i.denoise.duration_ms"], 13)
        self.assertEqual(len(rounds), 2)
        failed = rounds[-1]
        self.assertEqual(failed.parent, inference.context)
        self.assertEqual(failed.status.status_code, trace.StatusCode.ERROR)
        self.assertEqual(failed.attributes["error.type"], "RuntimeError")
        self.assertEqual(failed.attributes["t2i.denoise.step.index"], 1)
        self.assertEqual(failed.attributes["t2i.denoise.unet.duration_ms"], 13)
        self.assertEqual(failed.end_time - failed.start_time, 15_000_000)
        self.assertFalse(failed.events)
        self.assertNotIn("private prompt", str(failed.attributes))

    def test_exception_in_scaling_records_first_failed_round_without_unet(self):
        model = Model(self.clock)
        failure = ValueError("bad scheduler input")

        def broken_scale(*args, **kwargs):
            self.clock.advance(2)
            raise failure

        model.pipe.scheduler.scale_model_input = Mock(side_effect=broken_scale)
        with self.assertRaises(ValueError) as raised:
            self.execute(model)
        self.assertIs(raised.exception, failure)
        model.pipe.scheduler.scale_model_input.assert_called_once_with(model.latents, 0)
        self.assertEqual(model.pipe.unet.calls, 0)
        inference, (failed,) = self.spans()
        self.assertEqual(inference.attributes["t2i.denoise.steps.completed"], 0)
        self.assertEqual(inference.attributes["t2i.denoise.duration_ms"], 0)
        self.assertEqual(failed.status.status_code, trace.StatusCode.ERROR)
        self.assertEqual(failed.attributes["t2i.denoise.step.index"], 0)
        self.assertEqual(failed.attributes["t2i.denoise.unet.duration_ms"], 0)
        self.assertEqual(failed.end_time - failed.start_time, 2_000_000)

    def test_decode_error_does_not_add_a_failed_denoise_span(self):
        model = Model(self.clock)
        failure = RuntimeError("private tensor")
        model.pipe.vae.decode.side_effect = failure
        with self.assertRaises(RuntimeError) as raised:
            self.execute(model)
        self.assertIs(raised.exception, failure)
        model.pipe.vae.decode.assert_called_once_with(model.latents, return_dict=False)
        model.pipe.image_processor.postprocess.assert_not_called()
        inference, rounds = self.spans()
        self.assertEqual(inference.attributes["t2i.denoise.steps.completed"], 3)
        self.assertEqual(len(rounds), 3)
        self.assertTrue(all(r.status.status_code == trace.StatusCode.UNSET for r in rounds))
        decode = next(s for s in self.exporter.get_finished_spans() if s.name == "model decode latent")
        self.assertEqual(decode.parent, inference.context)
        self.assertEqual(decode.status.status_code, trace.StatusCode.ERROR)
        self.assertEqual(dict(decode.attributes), {"error.type": "RuntimeError"})
        self.assertFalse(decode.events)

    def test_span_creation_failure_preserves_progress_and_result(self):
        broken = Mock()
        broken.start_span.side_effect = RuntimeError("telemetry failure")
        model = Model(self.clock)
        self.execute(model, step_tracer=broken)
        self.assertEqual(model.pipe.unet.calls, 3)
        inference, rounds = self.spans()
        self.assertEqual(inference.attributes["t2i.denoise.steps.completed"], 3)
        self.assertEqual(rounds, [])

    def test_nested_installation_does_not_duplicate_round_spans(self):
        model = Model(self.clock)
        self.execute(model, install_twice=True)
        self.assertEqual(model.pipe.unet.calls, 3)
        inference, rounds = self.spans()
        self.assertEqual(inference.attributes["t2i.denoise.steps.completed"], 3)
        self.assertEqual(len(rounds), 3)

    def test_failed_last_hook_installation_restores_prior_methods_and_runs_once(self):
        class ReadOnlyPostprocess:
            def __setattr__(self, name, value):
                if name == "postprocess":
                    raise RuntimeError("fixture disallows postprocess override")
                super().__setattr__(name, value)

            def postprocess(self, pixels, *, output_type):
                return [model.image]

        model = Model(self.clock)
        model.pipe.image_processor = ReadOnlyPostprocess()
        self.execute(model)
        self.assertEqual(model.pipe.unet.calls, 3)
        model.pipe.encode_prompt.assert_called_once()
        model.pipe.vae.decode.assert_called_once()
        inference, rounds = self.spans()
        self.assertNotIn("t2i.denoise.steps.completed", inference.attributes)
        self.assertEqual(rounds, [])
        self.assertFalse(any(s.name.startswith("model encode") for s in self.exporter.get_finished_spans()))

    def test_disabled_and_unsampled_inference_skip_hooks(self):
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.sampling import ALWAYS_OFF

        provider = TracerProvider(sampler=ALWAYS_OFF, shutdown_on_exit=False)
        self.addCleanup(provider.shutdown)
        for test_provider in (trace.NoOpTracerProvider(), provider):
            with self.subTest(provider=type(test_provider).__name__):
                self.tracer = test_provider.get_tracer("test.unsampled")
                model = Model(self.clock)
                with patch("t2i_worker.denoising._DenoisingTiming") as timing:
                    self.execute(model)
                self.assertEqual(model.pipe.unet.calls, 3)
                model.pipe.image_processor.postprocess.assert_called_once()
                timing.assert_not_called()
        self.assertEqual(self.exporter.get_finished_spans(), ())
