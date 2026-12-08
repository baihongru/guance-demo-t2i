"""Run worker contracts against disposable real Redis inside local Linux containers."""

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from api_faults import require_local_docker, command, wait_until
from ops.config import ROOT, load
from ops.source import inventory


def validate_result(code, content):
    if code != "0":
        raise ValueError("Worker integration tests failed: exit " + code)
    match = re.search(r"Ran (\d+) tests? in ", content)
    if not match or int(match[1]) <= 0 or not re.search(r"^OK$", content, re.MULTILINE):
        raise ValueError("Missing successful non-empty unittest result")
    if "skipped" in content or re.search(
        r"^(FAILED|ERROR|FAIL)[ :()]", content, re.MULTILINE
    ):
        raise ValueError("Integration entry must execute every test successfully")
    return int(match[1])


def main():
    config, images = load(sys.argv[1])
    require_local_docker()
    name = "t2i-worker-test-" + uuid.uuid4().hex[:12]
    output = Path(sys.argv[2])
    source = output / "context"
    source.mkdir()
    report = {"passed": False, "cleanup_passed": False, "containers": []}
    network = None
    built = False
    errors = []
    image = "local/t2i-worker-tests:" + name

    def save():
        (output / "result.json").write_text(json.dumps(report, indent=2) + "\n")

    def interrupted(*_):
        raise KeyboardInterrupt("Test interrupted")

    previous = signal.signal(signal.SIGTERM, interrupted)
    try:
        files = [
            x
            for x in inventory(ROOT)
            if x["path"].startswith(("worker/", "contracts/"))
        ]
        (output / "worker-source-manifest.json").write_text(
            json.dumps(files, indent=2) + "\n"
        )
        for item in files:
            target = source / item["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / item["path"], target)
        # Reuse the hashed runtime subset without the model's diffusion stack.
        clients = {"redis", "requests", "charset-normalizer", "idna", "urllib3", "certifi"}
        telemetry = {"googleapis-common-protos", "protobuf", "packaging", "psutil",
                     "typing-extensions", "wrapt"}
        locked = []
        for line in (ROOT / "worker/requirements.lock").read_text().splitlines():
            name = line.partition("==")[0].lower().replace("_", "-")
            if name in clients | telemetry or name.startswith("opentelemetry-"):
                locked.append(line)
        (source / "requirements.lock").write_text("\n".join(locked) + "\n")
        (source / "Dockerfile").write_text("""ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}
WORKDIR /app
COPY requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/requirements.lock
COPY worker ./worker
COPY contracts ./contracts
ENV PYTHONPATH=/app/worker PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 65532:65532
CMD ["python", "-m", "unittest", "discover", "-s", "worker/tests", "-v"]
""")
        with (output / "build.log").open("w") as log:
            subprocess.run(
                [
                    "docker",
                    "build",
                    "--build-arg",
                    "PYTHON_IMAGE=" + images["python"],
                    "-t",
                    image,
                    str(source),
                ],
                cwd=ROOT,
                check=True,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=300,
            )
        built = True
        report["platform"] = command(
            "docker", "image", "inspect", image, "--format", "{{.Os}}/{{.Architecture}}"
        )
        report["image_id"] = command(
            "docker", "image", "inspect", image, "--format", "{{.Id}}"
        )
        network = command(
            "docker",
            "network",
            "create",
            "--internal",
            "--label",
            "t2i.test=" + name,
            name,
        )
        report["network"] = network
        save()

        def create(args):
            cid = command("docker", "create", "--label", "t2i.test=" + name, *args)
            report["containers"].append(cid)
            save()
            command("docker", "start", cid)
            return cid

        redis = create(
            [
                "--network",
                name,
                "--network-alias",
                "redis",
                "--memory",
                "256m",
                "--cpus",
                ".5",
                images["redis"],
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
            ]
        )

        def ready():
            if not (command("docker", "exec", redis, "redis-cli", "ping") == "PONG"):
                raise AssertionError(
                    'Integration check failed: command("docker", "exec", redis, "redis-cli", "ping") == "PONG"'
                )

        wait_until(ready, "isolated Redis")
        if not (command("docker", "exec", redis, "redis-cli", "DBSIZE") == "0"):
            raise AssertionError(
                'Integration check failed: command("docker", "exec", redis, "redis-cli", "DBSIZE") == "0"'
            )
        runner = create(
            [
                "--network",
                name,
                "--init",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--memory",
                "512m",
                "--cpus",
                "2",
                "--tmpfs",
                "/tmp:uid=65532,gid=65532",
                "--env",
                "REDIS_TEST_URL=redis://redis:6379/0",
                image,
            ]
        )
        code = command("docker", "wait", runner, timeout=120)
        # unittest writes stderr; keep both streams in its evidence file.
        with (output / "tests.log").open("w") as log:
            subprocess.run(
                ["docker", "logs", runner],
                stdout=log,
                stderr=subprocess.STDOUT,
                check=True,
                timeout=10,
            )
        content = (output / "tests.log").read_text()
        print(content)
        report["tests"] = validate_result(code, content)
        report["passed"] = True
    except BaseException as error:
        report["error"] = type(error).__name__ + ": " + str(error)
    finally:
        for cid in reversed(report["containers"]):
            try:
                command("docker", "rm", "-f", "-v", cid)
            except Exception as error:
                errors.append(str(error))
        if network:
            try:
                command("docker", "network", "rm", network)
            except Exception as error:
                errors.append(str(error))
        if built:
            try:
                command("docker", "image", "rm", image)
            except Exception as error:
                errors.append(str(error))
        if not errors:
            shutil.rmtree(source)
        report["cleanup_passed"] = not errors
        if errors:
            report["cleanup_errors"] = errors
        save()
        signal.signal(signal.SIGTERM, previous)
    print(json.dumps(report, indent=2))
    print("Evidence:", output)
    return 0 if report["passed"] and report["cleanup_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
