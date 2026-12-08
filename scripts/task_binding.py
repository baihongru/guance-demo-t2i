"""Read-only pre-deletion binding shared by HTTP and browser acceptance."""

import json
import os
import sys
from ops.config import digest, load
from ops.runtime import write_json

FIELDS = (
    "task_id",
    "owner",
    "created_ms",
    "group_id",
    "prompt",
    "status",
    "image_ready",
)
READ_TASK = """
return cjson.encode(redis.call('HMGET', KEYS[1],
 'task_id','owner','created_ms','group_id','prompt','status','image_ready'))
"""


def validate_binding(binding, task_id, target, owner, run_id=None):
    if (
        not isinstance(binding, dict)
        or binding.get("verified") is not True
        or binding.get("task", {}).get("task_id") != task_id
        or binding.get("task", {}).get("owner") != owner
        or binding.get("task", {}).get("status") != "succeeded"
        or binding.get("task", {}).get("image_ready") != "true"
        or binding.get("context") != target["context"]
        or binding.get("namespace") != target["namespace"]
        or (run_id is not None and binding.get("run_id") != run_id)
    ):
        raise ValueError(
            "No matching pre-deletion target binding; absence is not cleanup proof"
        )


def bind_target(task):
    from ops.commands import Project

    specification = json.loads(os.environ["T2I_TARGET_BINDING"])
    config, images = load(specification["config_path"], "verify")
    if (
        config.source_sha256 != specification["config_sha256"]
        or digest(config) != specification["effective_sha256"]
    ):
        raise ValueError("Acceptance configuration changed before task binding")
    binding = Project(config, images).bind_task(task)
    binding["run_id"] = specification["run_id"]
    write_json(specification["output"], binding)
    return binding


if __name__ == "__main__":
    bind_target(json.load(sys.stdin))
