"""Ordered business steps with a stable execution and progress contract."""
from dataclasses import dataclass, field
from typing import Callable
import io
import threading
from .observability import observe


@dataclass(frozen=True)
class Step:
    name: str
    execute: Callable


@dataclass
class Context:
    task_id: str
    values: dict = field(default_factory=dict)
    on_step: Callable = lambda name: None


class Pipeline:
    def __init__(self, name, steps):
        self.name, self.steps = name, tuple(steps)
        names = [step.name for step in self.steps]
        if not names or any(not name for name in names) or len(set(names)) != len(names):
            raise ValueError("step names must be nonempty and unique")
        self._lock = threading.Lock()

    def run_step(self, step, context):
        context.on_step(step.name)
        with observe("pipeline " + step.name, attributes={
            "t2i.pipeline.name": self.name, "t2i.pipeline.step": step.name,
        }):
            return step.execute(context)

    def run(self, context):
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("pipeline instance is already running")
        try:
            for step in self.steps:
                self.run_step(step, context)
        finally:
            self._lock.release()


def build_pipeline(model, save_image):
    def preprocess(ctx):
        prompt = ctx.values["prompt"].strip()
        if not prompt:
            raise ValueError("empty prompt")
        ctx.values["prompt"] = prompt

    def inference(ctx):
        ctx.values["image"] = model.generate(ctx.values["prompt"], ctx.values["steps"], ctx.values["seed"], ctx.values["progress"])

    def encode(ctx):
        data = io.BytesIO()
        ctx.values.pop("image").save(data, format="PNG")
        data.seek(0)
        ctx.values["image_bytes"] = data

    def save(ctx):
        save_image(ctx.task_id, ctx.values.pop("image_bytes"))

    return Pipeline("text-to-image", [Step("preprocess", preprocess), Step("inference", inference), Step("encode", encode), Step("save", save)])
