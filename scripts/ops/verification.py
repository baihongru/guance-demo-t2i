"""Fail-closed comparison of a published candidate with running workloads."""

import re

APPLICATIONS = {
    "api": "api",
    "worker-a": "worker",
    "worker-b": "worker",
    "frontend": "frontend",
    "profile": "profile",
}


def check_images(releases, deployed, *, redis=None, replicas=None, required=()):
    components = dict(APPLICATIONS)
    if redis:
        components["redis"] = "redis"
    for name, component in components.items():
        release = {"digest": redis} if component == "redis" else releases[component]
        reference = release["digest"]
        if not re.fullmatch(r".+@sha256:[0-9a-f]{64}", reference):
            raise ValueError("Invalid published digest: " + component)
        live = deployed.get(name, {})
        if live.get("declared") != [reference]:
            raise ValueError("Deployment does not match candidate: " + name)
        count = live["replicas"]
        if replicas is not None and count != replicas[name]:
            raise ValueError("Deployment scale differs from configuration: " + name)
        if not count and name in required:
            raise ValueError("Business verification requires an online " + name)
        if live.get("settled") is not True or len(live.get("pods", [])) != count:
            raise ValueError("Deployment is not fully rolled out: " + name)
        for pod in live["pods"]:
            if pod.get("deleting") or pod.get("declared") != [reference]:
                raise ValueError("Pod does not match candidate: " + name)
            containers = pod.get("containers", [])
            if len(containers) != 1 or containers[0].get("ready") is not True:
                raise ValueError("Candidate container is not ready: " + name)
            container = containers[0]
            # CRI implementations expose a repository digest or an immutable config ID.
            # Accept only identities already bound by publication, never any arbitrary SHA.
            runtime_id = container.get("image_id") or ""
            identity = runtime_id.split("://", 1)[-1].rsplit("@", 1)[-1]
            if identity not in (reference.rsplit("@", 1)[1], release.get("artifact_id")):
                raise ValueError(
                    "Runtime image identity is not bound to publication: " + name
                )
            if not container.get("container_id"):
                raise ValueError("Missing running container identity: " + name)
