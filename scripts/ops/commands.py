"""Shared build and lifecycle implementation used by Make on every machine."""

import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from .config import ROOT, PROJECT, LABEL, COMPONENTS, digest, acceptance_timeout, public_rum_config
from .source import inventory
from .coordination import coordinate
from .render import render, operation

from .runtime import RUNTIME, RunRecord, config_identity, read_json, write_json
from .verification import check_images

SECRET_VERSION = "t2i.guance-demo/secret-version"
SERVICES = ("redis", "api", "profile", "worker-a", "worker-b", "frontend")
CREDENTIAL_CONSUMERS = ("worker-a", "worker-b", "api", "profile")


def run(args, **kwargs):
    kwargs.setdefault("check", True)
    return subprocess.run([str(a) for a in args], cwd=ROOT, **kwargs)


def component_hash(component, config, images):
    prefixes = {
        "api": (
            "cmd/api/",
            "internal/",
            "contracts/",
            "go.mod",
            "go.sum",
            "deploy/docker/api.",
        ),
        "worker": ("worker/", "contracts/", "deploy/docker/worker."),
        "frontend": ("frontend/", "deploy/docker/frontend", "deploy/docker/nginx."),
        "profile": ("cmd/profile/", "internal/", "contracts/", "go.mod", "go.sum",
                    "scripts/download_perfetto.py", "deploy/docker/profile."),
    }[component]
    files = [
        x
        for x in inventory(ROOT)
        if x["path"] == ".dockerignore" or x["path"].startswith(prefixes)
    ]
    return digest({"files": files, "build": config["build"], "images": images})


class Project:
    def __init__(self, config, images, *, runtime=None, state_path=None):
        self.config, self.images = config, images
        self.target = config["cluster"]
        self.runtime = Path(runtime or RUNTIME)
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.state_path = (
            Path(state_path)
            if state_path is not None
            else self.runtime / "state/release.json"
        )

    def kubectl(self, *args, namespace=True, **kwargs):
        lease = getattr(self, "lease", None)
        if lease and args[0] in ("apply", "scale", "delete", "exec", "cp", "patch", "create", "replace"):
            lease.check()
        context = self.target["context"]
        if not context or context.startswith("-"):
            raise ValueError("Set cluster.context explicitly in local configuration")
        command = ["kubectl", "--context", context]
        if namespace:
            command += ["--namespace", self.target["namespace"]]
        return run(command + list(args), **kwargs)

    def get(self, kind, name=None, timeout=30):
        args = (
            ["get", kind]
            + ([name] if name else [])
            + ["-o", "json", "--ignore-not-found"]
        )
        text = self.kubectl(
            *args, capture_output=True, text=True, timeout=timeout
        ).stdout.strip()
        return json.loads(text) if text else None

    def ownership(self, obj):
        metadata = obj["metadata"]
        owner = metadata.get("labels", {}).get(LABEL)
        if owner == PROJECT:
            return
        key = obj["kind"] + "/" + metadata["name"]
        raise ValueError("Resource ownership not authorized: " + key)

    def apply(self, objects):
        for obj in objects:
            if obj["kind"] == "Namespace":
                continue
            live = self.get(obj["kind"], obj["metadata"]["name"])
            if live:
                self.ownership(live)
        self.kubectl(
            "apply",
            "-f",
            "-",
            input=json.dumps({"apiVersion": "v1", "kind": "List", "items": objects}),
            text=True,
        )

    def namespace(self):
        name = self.target["namespace"]
        if self.get("namespace", name):
            return
        result = self.kubectl("create", "-f", "-", namespace=False, text=True,
                              input=json.dumps(operation("namespace", self.config, self.images, {})),
                              capture_output=True, check=False)
        if result.returncode and not self.get("namespace", name):
            raise ValueError("Cannot create target namespace " + name)

    def build(self, component="all", *, output_dir=None):
        with RunRecord(
            "build",
            self.config,
            target={
                "kind": "image-build",
                "registry": self.config["build"]["registry"],
            },
            directory=output_dir,
            runtime=self.runtime,
        ) as record:
            self._build(component, record)

    def _build(self, component, record):
        b = self.config["build"]
        if not b["registry"]:
            raise ValueError("Set build.registry before building images")
        engine = [b["engine"]]
        (self.runtime / "cache/resolved-wheels").mkdir(parents=True, exist_ok=True)
        state = read_json(self.state_path, {})
        for name in COMPONENTS if component == "all" else [component]:
            if name not in COMPONENTS:
                raise ValueError("Unknown component")
            if name == "profile":
                (RUNTIME / "cache/perfetto").mkdir(parents=True, exist_ok=True)
            image = b["registry"].rstrip("/") + "/" + name + ":" + b["tag"]
            output = record.directory / name
            output.mkdir()
            build_id_path = output / "artifact.iid"
            command = engine + [
                "build",
                "--platform",
                b["platform"],
                "--progress",
                "plain",
                "--iidfile",
                str(build_id_path),
                "-f",
                "deploy/docker/" + name + ".Dockerfile",
                "-t",
                image,
            ]
            if b["engine"] == "nerdctl" and b["buildkit_host"]:
                command += ["--buildkit-host", b["buildkit_host"]]
            args = {
                "api": {
                    "GO_IMAGE": self.images["go"],
                    "RUNTIME_IMAGE": self.images["runtime"],
                    "GOPROXY": b["goproxy"],
                },
                "worker": {
                    "PYTHON_IMAGE": self.images["python"],
                    "PIP_INDEX_URL": b["pip_index"],
                    "OFFLINE_WHEELS": str(b["offline_wheels"]).lower(),
                },
                "profile": {
                    "GO_IMAGE": self.images["go"],
                    "RUNTIME_IMAGE": self.images["runtime"],
                    "PYTHON_IMAGE": self.images["python"],
                    "GOPROXY": b["goproxy"],
                },
                "frontend": {
                    "NODE_IMAGE": self.images["node"],
                    "NGINX_IMAGE": self.images["nginx"],
                },
            }[name]
            for key, value in args.items():
                command += ["--build-arg", key + "=" + value]
            fingerprint = component_hash(name, self.config, self.images)
            print("Building " + name, flush=True)
            record.update(component=name, component_source=fingerprint)
            with (output / "build.log").open("w") as log:
                run(command + ["."], stdout=log, stderr=subprocess.STDOUT)
            if component_hash(name, self.config, self.images) != fingerprint:
                raise ValueError("Source changed while building " + name)
            try:
                build_id = build_id_path.read_text().strip()
                if not re.fullmatch(r"sha256:[0-9a-f]{64}", build_id):
                    raise ValueError("Builder did not return an immutable image ID")
                artifact_id = self.image_id(build_id)
                if self.image_id(image) != artifact_id:
                    raise ValueError(
                        "Build tag changed before its artifact could be recorded"
                    )
            finally:
                build_id_path.unlink(missing_ok=True)
            state[name] = {
                "image": image,
                "source": fingerprint,
                "build_id": build_id,
                "artifact_id": artifact_id,
                "build_record": str(record.path),
                "build_log": str(output / "build.log"),
            }
            write_json(output / "artifact.json", state[name])
            write_json(self.state_path, state)
            record.update(
                artifacts={**record.data.get("artifacts", {}), name: state[name]}
            )

    def release(self, component="all", published=False):
        state = read_json(self.state_path, {})
        for name in COMPONENTS if component == "all" else [component]:
            if name not in state or state[name].get("source") != component_hash(
                name, self.config, self.images
            ):
                raise ValueError(
                    "Missing or stale build for " + name + "; run make build"
                )
            if not state[name].get("artifact_id"):
                raise ValueError(
                    "Build record lacks immutable identity; run make build"
                )
            if (
                published
                and state[name].get("published_artifact_id")
                != state[name]["artifact_id"]
            ):
                raise ValueError(
                    "Published digest is not bound to this build; run make publish"
                )
            if published and not state[name].get("digest"):
                raise ValueError("Image is not published: " + name)
        return state

    def image_id(self, reference):
        value = run(
            [
                self.config["build"]["engine"],
                "image",
                "inspect",
                reference,
                "--format",
                "{{.Id}}",
            ],
            capture_output=True,
            text=True,
        ).stdout.strip()
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
            raise ValueError("Cannot identify immutable image artifact")
        return value

    def publish(self, component="all"):
        state = self.release(component)
        for name in COMPONENTS if component == "all" else [component]:
            record = state[name]
            image, artifact = record["image"], record["artifact_id"]
            engine = self.config["build"]["engine"]
            if self.image_id(image) != artifact:
                raise ValueError(
                    "Image tag no longer identifies the recorded build: " + name
                )
            repository = image.rsplit(":", 1)[0]
            build_id = record.get("build_id", "")
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", build_id):
                raise ValueError("Build record lacks a usable build ID; run make build")
            if self.image_id(build_id) != artifact:
                raise ValueError("Build ID no longer identifies the recorded artifact")
            # A private per-publication tag avoids another workspace racing the shared tag.
            reference = repository + ":publish-" + uuid.uuid4().hex
            # nerdctl's tag API accepts named references, unlike image inspect.
            # Fence a source-tag race by checking the private copy before any push.
            run([engine, "tag", image, reference])
            primary = None
            try:
                if self.image_id(reference) != artifact:
                    raise ValueError("Publication reference changed")
                run([engine, "push", reference])
                refs = json.loads(
                    run(
                        [
                            engine,
                            "image",
                            "inspect",
                            reference,
                            "--format",
                            "{{json .RepoDigests}}",
                        ],
                        capture_output=True,
                        text=True,
                    ).stdout
                )
                matches = sorted(
                    {ref for ref in refs if ref.startswith(repository + "@sha256:")}
                )
                if len(matches) != 1:
                    raise ValueError(
                        "Cannot identify unique published digest for " + name
                    )
                # Verify the registry object, not merely cached tag metadata.
                run(
                    [
                        engine,
                        "pull",
                        "--platform",
                        self.config["build"]["platform"],
                        matches[0],
                    ]
                )
                # nerdctl deduplicates a digest pull against an existing named
                # image and need not create a repository@digest lookup alias.
                # Its immutable manifest-ID lookup still identifies that object.
                pulled_id = matches[0].split("@", 1)[1] if engine == "nerdctl" else matches[0]
                if (
                    self.image_id(pulled_id) != artifact
                    or self.image_id(reference) != artifact
                ):
                    raise ValueError(
                        "Published digest does not identify the built artifact"
                    )
                record.update(digest=matches[0], published_artifact_id=artifact)
                write_json(self.state_path, state)
            except BaseException as error:
                primary = error
                raise
            finally:
                try:
                    run([engine, "image", "rm", reference])
                except Exception:
                    print(
                        "Local publication tag cleanup failed: " + reference,
                        file=sys.stderr,
                    )
                    if primary is None:
                        raise

    def rendered(self, published=False):
        state = (
            self.release(published=True)
            if published
            else {}
        )
        with RunRecord("render", self.config, runtime=self.runtime) as record:
            path = render(
                self.config, self.images, state, record.directory / "rendered"
            )
            record.update(releases=state, manifest=str(path))
            return path

    def objects(self, published=False):
        return self._yaml_objects(self.rendered(published))

    @staticmethod
    def _yaml_objects(path):
        # PyYAML is a pinned operations dependency, independent of worker/torch.
        import yaml

        return list(yaml.safe_load_all(path.read_text()))

    def storage(self):
        objects = self.objects()
        self.namespace()
        self.apply([x for x in objects if x["kind"] == "PersistentVolumeClaim"])

    def credentials(self):
        return self.credential_snapshot()[0]

    def credential_snapshot(self):
        secret = self.get("Secret", self.target["application_secret"])
        if not secret or any(
            not secret.get("data", {}).get(k) for k in ("APP_PASSWORD", "WORKER_TOKEN")
        ):
            raise ValueError("Application Secret is missing required keys")
        credentials = {
            key: base64.b64decode(secret["data"][key]).decode()
            for key in ("APP_PASSWORD", "WORKER_TOKEN")
        }
        if not all(credentials.values()):
            raise ValueError("Application credentials cannot be empty")
        metadata = secret["metadata"]
        # Public Kubernetes identity only: never publish a credential hash.
        version = metadata["uid"] + ":" + metadata["resourceVersion"]
        return credentials, version

    def require_secret_version(self, expected):
        if self.credential_snapshot()[1] != expected:
            raise ValueError("Secret changed during deployment; rerun make deploy")

    @staticmethod
    def secret_identity(secret):
        meta = secret["metadata"]
        return meta["uid"] + ":" + meta["resourceVersion"]

    def owned_pods(self, obj):
        selector = ",".join(k + "=" + v for k, v in obj["spec"]["selector"]["matchLabels"].items())
        def selected(kind):
            return json.loads(self.kubectl("get", kind, "-l", selector, "-o", "json",
                                          text=True, capture_output=True, timeout=15).stdout)["items"]
        def controller(resource):
            return next((r["uid"] for r in resource["metadata"].get("ownerReferences", []) if r.get("controller")), None)
        pods = selected("pods")
        replicasets = {r["metadata"]["uid"] for r in selected("rs") if controller(r) == obj["metadata"]["uid"]}
        if any(controller(p) not in replicasets for p in pods):
            raise ValueError("Pod ownership mismatch: " + obj["metadata"]["name"])
        return sorted(pods, key=lambda p: p["metadata"]["uid"])

    def stop_deployments(self, resources):
        for obj in resources:
            name = obj["metadata"]["name"]
            self.kubectl("scale", "deployment/" + name, "--replicas=0")
        for obj in resources:
            name = obj["metadata"]["name"]
            timeout = 90 + obj["spec"]["template"]["spec"].get("terminationGracePeriodSeconds", 30)
            deadline = time.monotonic() + timeout
            while self.owned_pods(obj):
                if time.monotonic() >= deadline:
                    raise ValueError("Timed out stopping " + name)
                time.sleep(1)
            live = self.get("deployment", name)
            if live["metadata"]["uid"] != obj["metadata"]["uid"] or live["spec"]["replicas"] != 0:
                raise ValueError("Unexpected identity or scale while stopping " + name)

    def verify_credentials(self, credentials):
        payload = json.dumps(
            {**credentials, "APP_USERNAME": self.config["application"]["username"]}
        )
        workers = [p for name in ("worker-a", "worker-b")
                   for p in self.owned_pods(self.get("Deployment", name))]
        for pod in workers:
            # The script reads credentials from stdin and prints no values.
            self.kubectl(
                "exec",
                "-i",
                "pod/" + pod["metadata"]["name"],
                "--",
                "python",
                "-c",
                (ROOT / "scripts/check_credentials.py").read_text(),
                input=payload,
                text=True,
                capture_output=True,
                timeout=60,
            )

    def download_model(self):
        source = Path(self.config["storage"]["model_source"]).resolve()
        sys.path.insert(0, str(ROOT / "worker"))
        from t2i_worker.model import verify_model
        if not source.exists():
            source.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=source.parent) as directory:
                staged = Path(directory) / "model"
                run([sys.executable, "scripts/download_model.py", "--dest", staged])
                staged.rename(source)
        verify_model(source)
        return source

    def model(self, copy=False):
        state = self.release("worker", published=True)
        pvc = self.get("pvc", "models")
        if not pvc:
            raise ValueError("Run make storage first")
        self.ownership(pvc)
        name = "model-check-" + uuid.uuid4().hex[:10]
        pod = operation("model-check", self.config, self.images, state, name=name, copy=copy)
        created = False
        primary = None
        try:
            self.kubectl("create", "-f", "-", input=json.dumps(pod), text=True)
            created = True
            self.kubectl(
                "wait", "--for=condition=Ready", "pod/" + name, "--timeout=180s"
            )
            if copy:
                status = self.kubectl("exec", name, "--", "python", "-c",
                    'from pathlib import Path; p=Path("/models/tiny-sd"); print("present" if p.exists() or p.is_symlink() else "empty")',
                    capture_output=True, text=True).stdout.strip()
                if status == "empty":
                    source = self.download_model()
                    stage = "/models/." + name
                    try:
                        self.kubectl("cp", str(source), name + ":" + stage)
                        self.kubectl("exec", name, "--", "python", "-c",
                            'from pathlib import Path; import sys; from t2i_worker.model import verify_model; '
                            'p=Path(sys.argv[1]); verify_model(p); p.rename("/models/tiny-sd")', stage)
                    finally:
                        self.kubectl("exec", name, "--", "python", "-c",
                            'import pathlib,shutil,sys; p=pathlib.Path(sys.argv[1]); '
                            'shutil.rmtree(p) if p.exists() else None', stage)
                elif status != "present":
                    raise ValueError("Cannot determine model volume state")
            self.kubectl(
                "exec",
                name,
                "--",
                "python",
                "-c",
                'from pathlib import Path; from t2i_worker.model import verify_model; m=verify_model(Path("/models/tiny-sd")); print("Verified model files:",len(m["files"]))',
            )
        except BaseException as error:
            primary = error
            raise
        finally:
            if created:
                try:
                    self.kubectl("delete", "pod", name, "--wait=true", "--timeout=60s")
                except Exception as cleanup:
                    print(
                        "Model check cleanup failed; remaining pod: " + name,
                        file=sys.stderr,
                    )
                    if primary is None:
                        raise cleanup

    def deploy(self):
        objects = self.objects(published=True)
        with coordinate(self, "deploy"):
            self.apply_deployment(objects)

    def apply_deployment(self, objects):
        # Finish all ownership/configuration checks before any deployment mutation.
        credentials, secret_version = self.credential_snapshot()
        profile_secret = self.get("Secret", "t2i-profile-access")
        if not profile_secret or not profile_secret.get("data", {}).get("PROFILE_READ_TOKEN"):
            raise ValueError("Run make prepare or make credentials before deploying")
        profile_version = self.secret_identity(profile_secret)
        before = {}
        consumers = {}
        for obj in objects:
            if (
                obj["kind"] == "Deployment"
                and obj["metadata"]["name"] in CREDENTIAL_CONSUMERS
            ):
                metadata = operation("secret-version", self.config, self.images, {},
                                     secret_version=secret_version)["spec"]["template"]["metadata"]
                obj["spec"]["template"].setdefault("metadata", {}).setdefault("annotations", {}).update(metadata["annotations"])
            if obj["kind"] == "Deployment" and obj["metadata"]["name"] == "profile":
                obj["spec"]["template"]["metadata"]["annotations"]["t2i.guance-demo/profile-secret-version"] = profile_version
            live = self.get(obj["kind"], obj["metadata"]["name"])
            if live:
                self.ownership(live)
                if obj["kind"] == "PersistentVolumeClaim":
                    before[obj["metadata"]["name"]] = live["metadata"]["uid"]
                if (
                    obj["kind"] == "Deployment"
                    and obj["metadata"]["name"] in CREDENTIAL_CONSUMERS
                ):
                    consumers[obj["metadata"]["name"]] = live
        # kubectl computes the patch with the same last-applied semantics as apply.
        changed_dependencies = False
        for obj in objects:
            if obj["kind"] == "Deployment" and obj["metadata"]["name"] in ("redis", "api", "profile"):
                live = self.get("Deployment", obj["metadata"]["name"])
                if live:
                    planned = json.loads(self.kubectl("apply", "--dry-run=server", "-f", "-", "-o", "json",
                        input=json.dumps(obj), capture_output=True, text=True).stdout)
                    if (planned["spec"]["template"] != live["spec"]["template"] or
                            obj["spec"]["replicas"] < live["spec"]["replicas"]):
                        changed_dependencies = True
        self.model()
        self.require_secret_version(secret_version)
        if changed_dependencies or any(
            obj["spec"]["template"]
            .get("metadata", {})
            .get("annotations", {})
            .get(SECRET_VERSION)
            != secret_version
            for obj in consumers.values()
        ):
            # Stop old token consumers before starting the API with the new token.
            self.stop_deployments([consumers[n] for n in ("worker-a", "worker-b") if n in consumers])
            for name in ("api", "profile"):
                if (name in consumers and consumers[name]["spec"]["template"].get("metadata", {})
                        .get("annotations", {}).get(SECRET_VERSION) != secret_version):
                    self.stop_deployments([consumers[name]])
        self.require_secret_version(secret_version)
        self.apply([o for o in objects if o["kind"] not in ("Deployment", "Service")])
        # Apply the internal service before public endpoints.
        self.apply(
            [
                o
                for o in objects
                if o["kind"] == "Service" and o["metadata"]["name"] == "api"
            ]
        )
        self.apply(
            [
                o
                for o in objects
                if o["kind"] == "Service" and o["metadata"]["name"] != "api"
            ]
        )
        for name in SERVICES:
            self.require_secret_version(secret_version)
            self.apply(
                [
                    o
                    for o in objects
                    if o["kind"] == "Deployment" and o["metadata"]["name"] == name
                ]
            )
            self.wait_for_scale(self.get("deployment", name), self.config["replicas"][name])
        self.verify_credentials(credentials)
        if self.secret_identity(self.get("Secret", "t2i-profile-access")) != profile_version:
            raise ValueError("Profile Secret changed during deployment")
        self.require_secret_version(secret_version)
        check_images(self.release(published=True), self.deployed_images(), redis=self.images["redis"],
                     replicas=self.config["replicas"])
        for name, uid in before.items():
            if self.get("pvc", name)["metadata"]["uid"] != uid:
                raise ValueError("PVC identity changed: " + name)
        write_json(
            self.runtime / "state/deployment-state.json",
            {
                "context": self.target["context"],
                "namespace": self.target["namespace"],
                "pvc_uids": before,
                "release": self.release(published=True),
                "secret_version": secret_version,
                "profile_secret_version": profile_version,
                "configuration": config_identity(self.config),
                "replicas": dict(self.config["replicas"]),
                "manifest_sha256": digest(objects),
                "worker_authentication_checked": [n for n in ("worker-a", "worker-b") if self.config["replicas"][n]],
            },
        )
        print("Deployment ready; run make verify for actual model acceptance")

    def lifecycle(self, action):
        resources = {name: self.get("deployment", name) for name in SERVICES}
        if not all(resources.values()):
            raise ValueError("Deployment is incomplete; run make deploy")
        for obj in resources.values():
            self.ownership(obj)
            self.owned_pods(obj)
        before = {name:self.get("pvc", name)["metadata"]["uid"] for name in ("models", "artifacts", "profiles", "redis-data")}
        desired = self.config["replicas"]
        if action == "restart":
            lease = self.lease
            uids = {name:obj["metadata"]["uid"] for name,obj in resources.items()}
            if lease.journal is None:
                counts = {name:obj["spec"]["replicas"] for name,obj in resources.items()}
                if not any(counts.values()):
                    print("All services are already stopped")
                    return
                lease.journal = {"uids":uids, "counts":counts}
                lease.update()
            if lease.journal["uids"] != uids:
                raise ValueError("Deployment identities changed during interrupted restart")
            desired = lease.journal["counts"]
        completed = []
        try:
            if action in ("stop", "restart"):
                for group in (("frontend",), ("worker-b", "worker-a"), ("profile",), ("api",), ("redis",)):
                    batch = [resources[n] for n in group if action == "stop" or desired[n]]
                    name = ",".join(group)
                    self.stop_deployments(batch)
                    completed.extend("stopped " + o["metadata"]["name"] for o in batch)
            if action in ("start", "restart"):
                for name in SERVICES:
                    count = desired[name]
                    self.kubectl("scale", "deployment/" + name, "--replicas=" + str(count))
                    self.wait_for_scale(resources[name], count)
                    completed.append(f"{name} at {count}")
        except Exception:
            target = {service: (0 if action == "stop" else desired[service]) for service in SERVICES}
            print("Lifecycle interrupted at " + name + "; completed: " + ", ".join(completed)
                  + "; remaining target to verify: " + json.dumps(target), file=sys.stderr)
            raise
        for name, uid in before.items():
            if self.get("pvc", name)["metadata"]["uid"] != uid:
                raise ValueError("PVC changed during lifecycle operation")

        if action == "restart":
            self.lease.journal = None
        if action == "start":
            print("Configured scale restored. Apply Pod-template changes with make deploy.")

    def wait_for_scale(self, obj, count):
        name = obj["metadata"]["name"]
        timeout = 180 + obj["spec"]["template"]["spec"].get("terminationGracePeriodSeconds", 30)
        self.kubectl("rollout", "status", "deployment/" + name, "--timeout=" + str(timeout) + "s")
        deadline = time.monotonic() + timeout
        while True:
            live = self.get("deployment", name)
            if live["metadata"]["uid"] != obj["metadata"]["uid"] or live["spec"]["replicas"] != count:
                raise ValueError("Deployment identity or requested scale changed: " + name)
            pods = self.owned_pods(live)
            if len(pods) == count and all(
                not p["metadata"].get("deletionTimestamp") and
                any(c["type"] == "Ready" and c["status"] == "True" for c in p["status"].get("conditions", []))
                for p in pods
            ):
                return
            if time.monotonic() >= deadline:
                raise ValueError("Timed out waiting for actual Pod count/readiness: " + name)
            time.sleep(1)

    def migrate_queues(self):
        for name in ("api", "worker-a", "worker-b"):
            deployment = self.get("deployment", name)
            if not deployment:
                continue
            self.ownership(deployment)
            if deployment["spec"].get("replicas", 1) != 0:
                raise ValueError(
                    "Stop API and workers before migrating queues: make stop"
                )
            selector = deployment["spec"]["selector"]["matchLabels"]
            pods = self.kubectl(
                "get",
                "pods",
                "-l",
                ",".join(k + "=" + v for k, v in selector.items()),
                "-o",
                "name",
                capture_output=True,
                text=True,
            ).stdout.split()
            if pods:
                self.kubectl("wait", "--for=delete", *pods, "--timeout=90s")
        redis = self.get("deployment", "redis")
        if not redis:
            raise ValueError("Existing Redis deployment required")
        self.ownership(redis)
        self.kubectl("scale", "deployment/redis", "--replicas=1")
        self.kubectl("rollout", "status", "deployment/redis", "--timeout=180s")
        result = self.kubectl(
            "exec",
            "deployment/redis",
            "--",
            "redis-cli",
            "--raw",
            "EVAL",
            (ROOT / "contracts/migrate_queues.lua").read_text(),
            "0",
            *self.config["application"]["groups"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        if not result.isdecimal():
            raise ValueError("Queue migration refused: " + result)
        print(
            "Migrated queues: "
            + result
            + "; Redis remains running; deploy the new API and workers together"
        )

    def bind_task(self, task):
        from task_binding import FIELDS, READ_TASK
        from .runtime import now

        task_id = task.get("task_id", "")
        if not re.fullmatch(r"[0-9a-f]{32}", task_id):
            raise ValueError("Invalid acceptance task identity")
        expected = {
            key: str(task[key])
            for key in ("task_id", "created_ms", "group_id", "prompt")
        }
        if expected["group_id"] not in self.config["application"]["groups"]:
            raise ValueError("Task group is outside the configured execution groups")
        expected.update(
            owner=self.config["application"]["username"],
            status="succeeded",
            image_ready="true",
        )
        resources = {}
        for name in ("api", "redis"):
            obj = self.get("Deployment", name, timeout=10)
            if not obj:
                raise ValueError("Missing target deployment: " + name)
            self.ownership(obj)
            resources[name] = obj["metadata"]["uid"]
        actual = json.loads(
            self.kubectl(
                "exec",
                "deployment/redis",
                "--",
                "redis-cli",
                "--raw",
                "EVAL",
                READ_TASK,
                "1",
                "task:" + task_id,
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout
        )
        if not isinstance(actual, list) or len(actual) != len(FIELDS):
            raise ValueError("Invalid target task response")
        actual = dict(zip(FIELDS, actual))
        if any(actual[k] != value for k, value in expected.items()):
            raise ValueError(
                "Task is missing or mismatched in the configured cluster; refusing acceptance deletion"
            )
        return {
            "verified": True,
            "verified_at": now(),
            "context": self.target["context"],
            "namespace": self.target["namespace"],
            "task": actual,
            "deployment_uids": resources,
        }

    def verify_cleanup(self, task_id, binding=None):
        from cleanup import REDIS_CLEANUP, wait_for_cleanup
        from task_binding import validate_binding

        validate_binding(
            binding, task_id, self.target, self.config["application"]["username"]
        )

        if not re.fullmatch(r"[0-9a-f]{32}", task_id):
            raise ValueError("Invalid acceptance task identity")
        for name in ("api", "redis"):
            obj = self.get("deployment", name, timeout=10)
            self.ownership(obj)
            if obj["metadata"]["uid"] != binding["deployment_uids"][name]:
                raise ValueError("Target deployment changed after task binding")

        def probe():
            redis = self.kubectl(
                "exec",
                "deployment/redis",
                "--",
                "redis-cli",
                "--raw",
                "EVAL",
                REDIS_CLEANUP,
                "0",
                task_id,
                self.config["application"]["username"],
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout.strip()
            if redis not in ("0", "1"):
                raise ValueError("Cannot verify persisted cleanup state")
            file = self.kubectl(
                "exec",
                "deployment/api",
                "--",
                "sh",
                "-c",
                'test -r /data && test -x /data || exit 2; if [ ! -e "$1" ] && [ ! -L "$1" ]; then echo gone; else echo present; fi',
                "check",
                "/data/" + task_id,
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout.strip()
            if file not in ("gone", "present"):
                raise ValueError("Cannot verify artifact directory")
            return {"redis_purged": redis == "1", "directory_absent": file == "gone"}

        return wait_for_cleanup(probe)

    def verify_profile_cleanup(self, task_id):
        if not re.fullmatch(r"[0-9a-f]{32}", task_id):
            raise ValueError("Invalid Profile cleanup identity")
        from cleanup import wait_for_cleanup

        def probe():
            queued = self.kubectl("exec", "deployment/redis", "--", "redis-cli", "ZSCORE",
                                  "profiles:cleanup", task_id, capture_output=True, text=True, timeout=10).stdout.strip()
            file = self.kubectl("exec", "deployment/profile", "--", "sh", "-c",
                                'test -r /data && test -x /data || exit 2; if [ ! -e "$1" ]; then echo gone; else echo present; fi',
                                "check", "/data/" + task_id + ".json.gz",
                                capture_output=True, text=True, timeout=10).stdout.strip()
            if file not in ("gone", "present"):
                raise ValueError("Cannot verify Profile file cleanup")
            return {"redis_purged": not queued, "directory_absent": file == "gone"}

        return wait_for_cleanup(probe)

    def deployed_images(self):
        images = {}
        for name in ("api", "worker-a", "worker-b", "frontend", "profile", "redis"):
            obj = self.get("Deployment", name)
            if not obj:
                raise ValueError("Missing deployed component: " + name)
            self.ownership(obj)
            pods = self.owned_pods(obj)
            count = obj["spec"]["replicas"]
            images[name] = {
                "deployment_uid": obj["metadata"]["uid"],
                "generation": obj["metadata"].get("generation"),
                "replicas": count,
                "settled": (
                    obj.get("status", {}).get("observedGeneration")
                    == obj["metadata"].get("generation")
                    and all(
                        obj.get("status", {}).get(key, 0) == count
                        for key in (
                            "replicas",
                            "updatedReplicas",
                            "readyReplicas",
                            "availableReplicas",
                        )
                    )
                ),
                "declared": [
                    c["image"] for c in obj["spec"]["template"]["spec"]["containers"]
                ],
                "pods": [
                    {
                        "uid": p["metadata"]["uid"],
                        "deleting": bool(p["metadata"].get("deletionTimestamp")),
                        "declared": [c["image"] for c in p["spec"]["containers"]],
                        "containers": [
                            {
                                "name": c["name"],
                                "image": c.get("image"),
                                "image_id": c.get("imageID"),
                                "container_id": c.get("containerID"),
                                "ready": c.get("ready", False),
                                "restart_count": c.get("restartCount"),
                            }
                            for c in p.get("status", {}).get("containerStatuses", [])
                        ],
                    }
                    for p in pods
                ],
            }
        return images

    def verify(self, browser=False, rum_mode=None, profile=False, group_check=False):
        if profile:
            action = "test-profile-browser"
        elif rum_mode:
            action = "test-rum-" + rum_mode
        else:
            action = "test-browser" if browser else ("verify-http-task" if group_check else "verify")
        with RunRecord(action, self.config, runtime=self.runtime) as record:
            report_path = record.directory / (
                "browser.json" if browser else "acceptance.json"
            )
            record.update(
                phase="credentials",
                deployed_images=None,
                local_releases=read_json(self.state_path, {}),
            )
            try:
                if (
                    browser
                    and self.config["acceptance"]["base_url"]
                    != self.target["public_origin"]
                ):
                    raise ValueError(
                        "Browser acceptance.base_url must equal public_origin"
                    )
                credentials = self.credentials()
                record.update(phase="deployment-identity")
                releases = self.release(published=True)
                initial = self.deployed_images()
                record.update(local_releases=releases, deployed_images=initial)
                required = ["api", "redis", "frontend", "worker-a", "worker-b"]
                if profile:
                    required.append("profile")
                check_images(releases, initial, redis=self.images["redis"], replicas=self.config["replicas"], required=required)
                timeout = acceptance_timeout(self.config)
                env = {
                    **os.environ,
                    "APP_USERNAME": self.config["application"]["username"],
                    "APP_PASSWORD": credentials["APP_PASSWORD"],
                    "T2I_TARGET_BINDING": json.dumps(
                        {
                            "config_path": self.config.source,
                            "config_sha256": self.config.source_sha256,
                            "effective_sha256": digest(self.config),
                            "run_id": record.data["run_id"],
                            "output": str(record.directory / "binding.json"),
                        }
                    ),
                    "T2I_BINDING_PYTHON": sys.executable,
                    "T2I_TEST_FIXTURE": "",
                }
                record.update(phase="business", task_timeout_seconds=timeout)
                if browser:
                    env.update(
                        BASE_URL=self.config["acceptance"]["base_url"],
                        T2I_TASK_TIMEOUT_SECONDS=str(timeout),
                        T2I_EVIDENCE_PATH=str(report_path),
                    )
                    if self.config["development"]["browser_executable"]:
                        env["CHROME_PATH"] = self.config["development"][
                            "browser_executable"
                        ]
                    if rum_mode:
                        if not self.config['rum']['enabled']:
                            raise ValueError('RUM browser acceptance requires enabled runtime configuration')
                        env.update(T2I_RUM_MODE=rum_mode, T2I_RUM_CONFIG=json.dumps(public_rum_config(self.config)))
                    else:
                        env.pop('T2I_RUM_MODE', None)
                        env.pop('T2I_RUM_CONFIG', None)
                    env.pop("T2I_TEST_PROFILE", None)
                    if profile:
                        secret = self.get("Secret", "t2i-profile-access")
                        token = (secret or {}).get("data", {}).get("PROFILE_READ_TOKEN")
                        if not token:
                            raise ValueError("Profile read credential unavailable")
                        env.update(T2I_TEST_PROFILE="1", PROFILE_READ_TOKEN=base64.b64decode(token).decode(),
                                   PROFILE_BASE_URL=self.target["profile_public_origin"])
                    command = ["node", "scripts/browser.cjs"]
                else:
                    command = [
                        sys.executable,
                        "scripts/acceptance.py",
                        "--base",
                        self.config["acceptance"]["base_url"],
                        "--origin",
                        self.target["public_origin"],
                        "--output",
                        report_path,
                        "--task-timeout-seconds",
                        str(timeout),
                    ]
                with (record.directory / "output.log").open("w") as log:
                    run(command, env=env, stdout=log, stderr=subprocess.STDOUT)
                report = read_json(report_path)
                if not report or (browser and not report.get("passed")):
                    raise ValueError(
                        "Acceptance did not produce a successful business report"
                    )
                from task_binding import validate_binding

                binding = read_json(record.directory / "binding.json")
                validate_binding(
                    binding,
                    report["task_id"],
                    self.target,
                    self.config["application"]["username"],
                    record.data["run_id"],
                )
                for name, uid in binding["deployment_uids"].items():
                    if uid != record.data["deployed_images"][name]["deployment_uid"]:
                        raise ValueError(
                            "Acceptance target changed since image inspection"
                        )
                record.update(phase="persistent-cleanup", target_binding=binding)
                report["persistent_cleanup"] = self.verify_cleanup(
                    report["task_id"], binding
                )
                if profile:
                    if not report.get("profile", {}).get("perfetto_cpu_sql"):
                        raise ValueError("Perfetto did not verify CPU events")
                    report["profile"]["physical_cleanup"] = self.verify_profile_cleanup(report["task_id"])
                record.update(phase="candidate-recheck")
                final = self.deployed_images()
                record.update(final_deployed_images=final)
                check_images(releases, final, redis=self.images["redis"], replicas=self.config["replicas"], required=required)
                if final != initial:
                    raise ValueError(
                        "Workload version or container changed during acceptance"
                    )
                if (
                    digest(inventory(ROOT)) != record.data["source"]["sha256"]
                    or self.release(published=True) != releases
                ):
                    raise ValueError(
                        "Candidate source or publication changed during acceptance"
                    )
                from .config import load

                current_config, _ = load(self.config.source, "verify")
                if current_config.source_sha256 != self.config.source_sha256 or digest(
                    current_config
                ) != digest(self.config):
                    raise ValueError(
                        "Acceptance configuration changed during verification"
                    )
                report.update(file_cleanup_verified=True, passed=True, phase="complete")
                write_json(report_path, report)
                record.update(phase="complete")
            finally:
                # Preserve task identity and partial checks on every failure, including child process errors.
                record.update(
                    business=read_json(report_path),
                    target_binding=read_json(record.directory / "binding.json"),
                )
        print("Acceptance passed: " + str(record.path))

        return record

    def verify_groups(self):
        groups = set(self.config["application"]["groups"])
        covered = set()
        runs = []
        with RunRecord("verify", self.config, runtime=self.runtime) as summary:
            identity = None
            for _ in range(2 * len(groups)):
                task = self.verify(group_check=True)
                observed = (task.data["deployed_images"], task.data["source"]["sha256"], task.data["configuration"])
                if identity is not None and identity != observed:
                    raise ValueError("Workloads changed between execution-group checks")
                identity = observed
                group = task.data["business"]["group"]
                covered.add(group)
                runs.append({"group": group, "record": str(task.path)})
                summary.update(verified_groups=sorted(covered), tasks=runs)
                if covered == groups:
                    print("All configured groups verified: " + str(summary.path))
                    return
            raise ValueError("Did not observe configured execution groups: " + ", ".join(sorted(groups - covered)))

    def wheels(self, update=False):
        """Resolve in the same Linux/Python platform as the worker, with a clean output."""
        b = self.config["build"]
        destination = self.runtime / (
            "runs/dependency-update-" + uuid.uuid4().hex
            if update
            else "cache/resolved-wheels"
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_symlink():
            raise ValueError("Wheel destination cannot be a symlink")
        with tempfile.TemporaryDirectory(
            prefix="wheels-", dir=destination.parent
        ) as temporary:
            source = "worker/requirements.in" if update else "worker/requirements.lock"
            command = [
                b["engine"],
                "run",
                "--rm",
                "--platform",
                b["platform"],
                "--mount",
                f"type=bind,src={ROOT/source},dst=/requirements.txt,readonly",
                "--mount",
                f"type=bind,src={temporary},dst=/wheels",
                self.images["python"],
                "python",
                "-m",
                "pip",
                "download",
                "--only-binary=:all:",
                "--dest",
                "/wheels",
                "--index-url",
                b["pip_index"],
                "--extra-index-url",
                "https://download.pytorch.org/whl/cpu",
                "-r",
                "/requirements.txt",
            ]
            if not update:
                command += ["--require-hashes"]
            run(command)
            if update:
                run(
                    [
                        sys.executable,
                        "scripts/lock_dependencies.py",
                        temporary,
                        "worker/requirements.lock",
                    ]
                )
            if destination.exists():
                shutil.rmtree(destination)
            shutil.copytree(temporary, destination)
        print("Verified/resolved wheels: " + str(destination))

    def forward(self):
        from urllib.parse import urlparse

        origin = urlparse(self.target["public_origin"])
        if origin.scheme != "http" or origin.hostname not in ("localhost", "127.0.0.1"):
            raise ValueError(
                "Forward requires an http://localhost:port or http://127.0.0.1:port public_origin"
            )
        port = origin.port or 80
        self.kubectl(
            "port-forward",
            "--address",
            "127.0.0.1",
            "service/frontend",
            str(port) + ":8080",
        )
