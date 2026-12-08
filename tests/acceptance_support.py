"""Completed target binding for tests that isolate other acceptance stages."""

import json
from ops.runtime import write_json
from ops.commands import component_hash

REFERENCES = {
    name: "local/" + name + "@sha256:" + digit * 64
    for name, digit in (("api", "1"), ("worker", "2"), ("frontend", "3"), ("profile", "4"))
}
DEPLOYED = {
    name: {
        "deployment_uid": name + "-uid",
        "generation": 1,
        "replicas": 1,
        "settled": True,
        "declared": [REFERENCES[component]],
        "pods": [
            {
                "uid": name + "-pod",
                "deleting": False,
                "declared": [REFERENCES[component]],
                "containers": [
                    {
                        "name": component,
                        "image": REFERENCES[component],
                        "image_id": REFERENCES[component],
                        "ready": True,
                        "container_id": name + "-container",
                        "restart_count": 0,
                    }
                ],
            }
        ],
    }
    for name, component in (
        ("api", "api"),
        ("worker-a", "worker"),
        ("worker-b", "worker"),
        ("frontend", "frontend"),
        ("profile", "profile"),
    )
}
from copy import deepcopy
from ops.config import ROOT
redis_ref = json.loads((ROOT / "deploy/images.lock.json").read_text())["redis"]
DEPLOYED["redis"] = deepcopy(DEPLOYED["api"])
DEPLOYED["redis"]["deployment_uid"] = "redis-uid"
DEPLOYED["redis"]["declared"] = DEPLOYED["redis"]["pods"][0]["declared"] = [redis_ref]
DEPLOYED["redis"]["pods"][0]["containers"][0]["image_id"] = redis_ref


def install_release(project):
    records = {
        name: {
            "source": component_hash(name, project.config, project.images),
            "artifact_id": "sha256:" + "9" * 64,
            "published_artifact_id": "sha256:" + "9" * 64,
            "digest": reference,
        }
        for name, reference in REFERENCES.items()
    }
    write_json(project.state_path, records)
    return records


def write_binding(project, env, task_id):
    specification = json.loads(env["T2I_TARGET_BINDING"])
    write_json(
        specification["output"],
        {
            "verified": True,
            "run_id": specification["run_id"],
            "context": project.target["context"],
            "namespace": project.target["namespace"],
            "task": {
                "task_id": task_id,
                "owner": project.config["application"]["username"],
                "status": "succeeded",
                "image_ready": "true",
            },
            "deployment_uids": {name: name + "-uid" for name in ("api", "redis")},
        },
    )
