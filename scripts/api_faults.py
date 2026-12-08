"""Build the current API and exercise failures against a disposable local Redis."""

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zlib

from acceptance import Client

ROOT = Path(__file__).resolve().parents[1]
FAULT_GROUP = "fault-test"


def require_local_docker():
    # Docker's explicit context takes precedence over DOCKER_HOST.
    endpoint = (
        None if os.environ.get("DOCKER_CONTEXT") else os.environ.get("DOCKER_HOST")
    )
    endpoint = endpoint or command(
        "docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
    )
    if not endpoint.startswith("unix://"):
        raise RuntimeError("Use a local Docker Unix socket context for this test")


def command(*args, timeout=30):
    return subprocess.run(
        args, cwd=ROOT, check=True, capture_output=True, text=True, timeout=timeout
    ).stdout.strip()


def available_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_until(check, description, timeout=30):
    deadline = time.monotonic() + timeout
    while True:
        try:
            check()
            return
        except (
            AssertionError,
            urllib.error.URLError,
            subprocess.CalledProcessError,
        ) as error:
            if time.monotonic() >= deadline:
                raise RuntimeError("Timed out waiting for " + description) from error
            time.sleep(0.2)


def png_image():
    def chunk(kind, data):
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 256, 256, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress((b"\0" + b"\x40\x80\xc0" * 256) * 256))
        + chunk(b"IEND", b"")
    )


def exercise(client, container, password, token, checks, artifacts):
    def redis(*args):
        return command("docker", "exec", container, "redis-cli", "--raw", *args)

    client.request(
        "/api/login", "POST", {"username": "fault-test", "password": password}
    )
    first = client.request(
        "/api/tasks", "POST", {"prompt": "queued deletion check"}, 202
    )
    second = client.request(
        "/api/tasks", "POST", {"prompt": "expired upload check"}, 202
    )
    worker = secrets.token_hex(16)
    claimed_at = int(time.time() * 1000)
    result = redis(
        "EVAL",
        (ROOT / "contracts/claim.lua").read_text(),
        "2",
        "task:" + second["task_id"],
        "tasks:active",
        second["task_id"],
        worker,
        str(claimed_at),
        "1000",
        "10000",
    )
    assert result == "1", "Task claim failed"
    result = client.request(
        "/api/tasks/delete",
        "POST",
        {"task_ids": [first["task_id"], second["task_id"], "f" * 32]},
    )
    assert result["accepted"] == [first["task_id"]]
    assert {x["task_id"]: x["status"] for x in result["failed"]} == {
        second["task_id"]: 409,
        "f" * 32: 404,
    }
    client.request("/api/tasks/" + first["task_id"], expected=404)
    checks.update(queued_delete=True, running_delete_409=True, batch_missing_404=True)

    time.sleep(max(0, (claimed_at + 1100) / 1000 - time.time()))
    request = urllib.request.Request(
        client.base + "/internal/tasks/" + second["task_id"] + "/image",
        png_image(),
        method="PUT",
        headers={
            "Authorization": "Bearer " + token,
            "X-Worker-ID": worker,
            "Content-Type": "image/png",
        },
    )
    try:
        with client.opener.open(request, timeout=20):
            raise AssertionError("Expired upload accepted")
    except urllib.error.HTTPError as error:
        with error:
            assert error.code == 409, error.code
    checks["expired_png_upload_409"] = True

    def timed_out():
        assert client.request("/api/tasks/" + second["task_id"])["status"] == "failed"

    wait_until(timed_out, "background task deadline")
    assert redis("SAVE") == "OK"
    command("docker", "stop", "--time", "5", container)
    client.request("/api/me", expected=503)
    client.request("/readyz", expected=503)
    client.request("/api/tasks", "POST", {"prompt": "must not be accepted"}, 503)
    checks["redis_down_http_503"] = True
    command("docker", "start", container)
    wait_until(lambda: client.request("/readyz", expected=204), "Redis recovery")
    assert client.request("/api/me")["username"] == "fault-test"
    # A failed submission must not reappear after Redis recovers.
    assert [task["task_id"] for task in client.request("/api/tasks")] == [
        second["task_id"]
    ]
    assert client.request("/api/tasks/" + second["task_id"])["status"] == "failed"
    # An invisible deleted task can still have a real PNG and a durable retry intent.
    from cleanup import REDIS_CLEANUP, wait_for_cleanup

    job = client.request(
        "/api/tasks", "POST", {"prompt": "physical cleanup retry"}, 202
    )
    ident = job["task_id"]
    worker = secrets.token_hex(16)
    assert (
        redis(
            "EVAL",
            (ROOT / "contracts/claim.lua").read_text(),
            "2",
            "task:" + ident,
            "tasks:active",
            ident,
            worker,
            str(int(time.time() * 1000)),
            "60000",
            "60000",
        )
        == "1"
    )
    upload = urllib.request.Request(
        client.base + "/internal/tasks/" + ident + "/image",
        png_image(),
        method="PUT",
        headers={
            "Authorization": "Bearer " + token,
            "X-Worker-ID": worker,
            "Content-Type": "image/png",
        },
    )
    with client.opener.open(upload, timeout=10) as response:
        assert response.status == 204
    assert (
        redis(
            "EVAL",
            (ROOT / "contracts/finish.lua").read_text(),
            "2",
            "task:" + ident,
            "tasks:active",
            ident,
            worker,
            str(int(time.time() * 1000)),
            "succeeded",
            "",
            "1",
        )
        == "1"
    )
    directory = artifacts / ident
    assert (directory / "image.png").read_bytes() == png_image()

    # Separate real Redis databases represent two environments. Only Kubernetes
    # transport is adapted locally; the production task probe runs unchanged.
    from ops.config import load, LABEL, PROJECT
    from ops.commands import Project

    config, images = load(ROOT / "deploy/config.example.json")
    config["application"].update(username="fault-test", groups=[FAULT_GROUP])
    config["cluster"].update(context="isolated-local", namespace="target")
    target = Project(config, images)
    target.get = lambda kind, name, **kw: {
        "kind": "Deployment",
        "metadata": {"name": name, "uid": name + "-test", "labels": {LABEL: PROJECT}},
    }
    database = [1]

    def target_redis(*args, **kwargs):
        if args[:5] != ("exec", "deployment/redis", "--", "redis-cli", "--raw"):
            raise ValueError("Unexpected target probe")
        output = redis("-n", str(database[0]), *args[4:])
        return subprocess.CompletedProcess(args, 0, stdout=output)

    target.kubectl = target_redis
    try:
        target.bind_task(job)
    except ValueError:
        checks["foreign_target_task_rejected"] = True
    else:
        raise AssertionError("Task in another environment passed target binding")
    database[0] = 0
    proof = target.bind_task(job)
    assert proof["task"]["task_id"] == ident and proof["verified"]
    checks["target_task_identity_bound"] = True

    def probe():
        return {
            "redis_purged": redis("EVAL", REDIS_CLEANUP, "0", ident, "fault-test")
            == "1",
            "directory_absent": artifacts.is_dir() and not directory.exists(),
        }

    held = artifacts.with_name("artifacts-held")
    artifacts.rename(held)
    try:
        artifacts.write_text("intentional ENOTDIR test fault")
        client.request("/api/tasks/" + ident, "DELETE", expected=202)
        client.request("/api/tasks/" + ident, expected=404)
        client.request("/api/tasks/" + ident + "/image", expected=404)

        def backoff():
            assert (
                float(redis("ZSCORE", "tasks:cleanup", ident))
                > time.time() * 1000 + 10000
            )

        wait_until(backoff, "durable cleanup backoff", timeout=5)
        try:
            wait_for_cleanup(probe, timeout=0.2, interval=0.05)
        except TimeoutError:
            pass
        else:
            raise AssertionError("HTTP 404 incorrectly counted as physical cleanup")
        assert (held / ident / "image.png").exists()
        checks["hidden_is_not_purged"] = True
    finally:
        if artifacts.is_file():
            artifacts.unlink()
        held.rename(artifacts)
    checks["physical_cleanup"] = wait_for_cleanup(probe, timeout=40)
    checks["cleanup_retry_completed"] = True
    client.request("/api/logout", "POST", expected=204)
    client.request("/api/me", expected=401)
    checks.update(
        redis_recovery_preserves_session=True,
        failed_submit_not_persisted=True,
        redis_recovery_preserves_tasks=True,
        logout=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--redis-image", help="Optional immutable mirror reference (name@sha256:...)"
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__:
        parser.error("Run without Python -O; assertions are test checks")
    for tool in ("docker", "go"):
        if not shutil.which(tool):
            parser.error(tool + " is required")
    # Use the application's pinned Redis image unless an explicit mirror is supplied.
    image = (
        args.redis_image
        or json.loads((ROOT / "deploy/images.lock.json").read_text())["redis"]
    )
    if not re.fullmatch(r"\S+@sha256:[0-9a-f]{64}", image):
        parser.error("Redis image must be pinned by sha256 digest")
    output = args.output
    print("Test artifacts: " + str(output), flush=True)
    report = {"checks": {}, "test_passed": False, "cleanup_passed": False}
    api = None
    api_log = None
    cidfile = output / "redis.cid"
    work = output / "work"
    work.mkdir()
    cleanup_errors = []

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt("Test interrupted")

    previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        require_local_docker()
        with (output / "snapshot.log").open("w") as log:
            subprocess.run(
                [
                    sys.executable,
                    "scripts/snapshot.py",
                    str(output / "source-manifest.json"),
                ],
                cwd=ROOT,
                stdout=log,
                stderr=subprocess.STDOUT,
                check=True,
                timeout=30,
            )
        with (output / "build.log").open("w") as log:
            subprocess.run(
                ["go", "build", "-mod=readonly", "-o", str(work / "api"), "./cmd/api"],
                cwd=ROOT,
                stdout=log,
                stderr=subprocess.STDOUT,
                check=True,
                timeout=300,
            )
        with (output / "snapshot.log").open("a") as log:
            subprocess.run(
                [
                    sys.executable,
                    "scripts/snapshot.py",
                    str(output / "source-manifest.json"),
                    "--verify",
                ],
                cwd=ROOT,
                stdout=log,
                stderr=subprocess.STDOUT,
                check=True,
                timeout=30,
            )
        report["go_version"] = command("go", "version")
        report["redis_image"] = image
        try:
            command("docker", "image", "inspect", image)
        except subprocess.CalledProcessError:
            with (output / "pull.log").open("w") as log:
                subprocess.run(
                    ["docker", "pull", image],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    check=True,
                    timeout=300,
                )
        redis_port = available_port()
        command(
            "docker",
            "create",
            "--cidfile",
            str(cidfile),
            "--name",
            output.name.lower(),
            "--label",
            "t2i.test=" + output.name.lower(),
            "--publish",
            f"127.0.0.1:{redis_port}:6379",
            "--volume",
            "/data",
            "--memory",
            "256m",
            "--cpus",
            "0.5",
            image,
            "redis-server",
            "--appendonly",
            "yes",
            "--maxmemory",
            "128mb",
            "--maxmemory-policy",
            "noeviction",
        )
        container = cidfile.read_text().strip()
        report["redis_container_id"] = container
        (output / "result.json").write_text(json.dumps(report, indent=2) + "\n")
        command("docker", "start", container)

        def redis_ready():
            assert command("docker", "exec", container, "redis-cli", "ping") == "PONG"

        wait_until(redis_ready, "isolated Redis")
        port = available_port()
        base = f"http://127.0.0.1:{port}"
        password, token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        # Explicit settings prevent a developer's environment from targeting production.
        env = {
            "PATH": os.environ.get("PATH", ""),
            "LISTEN_ADDR": f"127.0.0.1:{port}",
            "REDIS_URL": f"redis://127.0.0.1:{redis_port}/0",
            "DATA_DIR": str(work / "artifacts"),
            "APP_USERNAME": "fault-test",
            "APP_PASSWORD": password,
            "WORKER_TOKEN": token,
            "PUBLIC_ORIGIN": base,
            "WORKER_GROUPS": FAULT_GROUP,
            "MAX_ACTIVE_TASKS": "8",
            "QUEUE_TIMEOUT": "30m",
            "TASK_RETENTION": "168h",
            "CLEANUP_INTERVAL": "100ms",
            "OTEL_SDK_DISABLED": "true",
        }
        api_log = (output / "api.log").open("w")
        api = subprocess.Popen(
            [str(work / "api")],
            cwd=ROOT,
            env=env,
            stdout=api_log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        report["api_pid"] = api.pid
        (output / "result.json").write_text(json.dumps(report, indent=2) + "\n")
        client = Client(base)
        client.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(client.jar),
        )

        def api_ready():
            if api.poll() is not None:
                raise RuntimeError("Isolated API exited; see api.log")
            client.request("/readyz", expected=204)

        wait_until(api_ready, "isolated API")
        exercise(
            client, container, password, token, report["checks"], work / "artifacts"
        )

        # Exercise the exact deployment credential probe against a real API restart.
        def credential_probe(probe_password, probe_token, worker_token, success):
            result = subprocess.run(
                [sys.executable, "scripts/check_credentials.py"],
                cwd=ROOT,
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "API_URL": base,
                    "WORKER_TOKEN": worker_token,
                },
                input=json.dumps(
                    {
                        "APP_USERNAME": "fault-test",
                        "APP_PASSWORD": probe_password,
                        "WORKER_TOKEN": probe_token,
                    }
                ),
                text=True,
                capture_output=True,
                timeout=40,
            )
            assert (
                result.returncode == 0
            ) == success, "Credential probe result mismatch"

        credential_probe(password, token, token, True)
        next_password, next_token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        credential_probe(next_password, next_token, next_token, False)
        api.terminate()
        api.wait(timeout=20)
        env.update(APP_PASSWORD=next_password, WORKER_TOKEN=next_token)
        api = subprocess.Popen(
            [str(work / "api")],
            cwd=ROOT,
            env=env,
            stdout=api_log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        report["api_pid"] = api.pid
        wait_until(api_ready, "API after credential rotation")
        credential_probe(next_password, next_token, token, False)
        credential_probe(password, next_token, next_token, False)
        credential_probe(next_password, token, token, False)
        credential_probe(next_password, next_token, next_token, True)
        report["checks"]["credential_rotation_and_stale_consumers"] = True
        # Exercise real entry-point initialization and SIGTERM for optional
        # telemetry modes; no host credentials/endpoints are inherited.
        api.terminate()
        api.wait(timeout=20)
        telemetry_modes = {
            "disabled": {"OTEL_SDK_DISABLED": "true"},
            "invalid": {"OTEL_SDK_DISABLED": "false", "OTEL_EXPORTER_OTLP_ENDPOINT": "://invalid"},
            "unreachable": {"OTEL_SDK_DISABLED": "false", "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc", "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:1", "OTEL_EXPORTER_OTLP_TIMEOUT": "100", "OTEL_METRIC_EXPORT_INTERVAL": "10", "OTEL_BSP_SCHEDULE_DELAY": "10"},
        }
        report["checks"]["telemetry_process_modes"] = {}
        for mode, settings in telemetry_modes.items():
            process_env = {k: v for k, v in env.items() if not k.startswith("OTEL_")}
            process_env.update(settings)
            api = subprocess.Popen([str(work / "api")], cwd=ROOT, env=process_env,
                                   stdout=api_log, stderr=subprocess.STDOUT, start_new_session=True)
            wait_until(api_ready, "API telemetry mode " + mode)
            credential_probe(next_password, next_token, next_token, True)
            started = time.monotonic()
            api.terminate()
            code = api.wait(timeout=8)
            elapsed = time.monotonic() - started
            assert code == 0 and elapsed < 7, "Telemetry changed process exit contract"
            report["checks"]["telemetry_process_modes"][mode] = {"business": True, "exit_code": code, "shutdown_seconds": elapsed}
        report["test_passed"] = True
    except (Exception, KeyboardInterrupt) as error:
        report["error"] = type(error).__name__ + ": " + str(error)
    finally:
        # Only handles/IDs created by this invocation are eligible for cleanup.
        if api is not None:
            try:
                if api.poll() is None:
                    api.terminate()
                    try:
                        api.wait(timeout=20)
                    except subprocess.TimeoutExpired:
                        api.kill()
                        api.wait(timeout=5)
            except Exception as error:
                cleanup_errors.append("API: " + str(error))
        if api_log is not None:
            api_log.close()
        if cidfile.exists():
            try:
                container = cidfile.read_text().strip()
                if not re.fullmatch(r"[0-9a-f]{64}", container):
                    raise ValueError("Invalid container ID; refusing cleanup")
                command("docker", "rm", "--force", "--volumes", container)
            except Exception as error:
                cleanup_errors.append("Redis: " + str(error))
        if not cleanup_errors:
            try:
                shutil.rmtree(work)
            except OSError as error:
                cleanup_errors.append("Work directory: " + str(error))
        report["cleanup_passed"] = not cleanup_errors
        if cleanup_errors:
            report["cleanup_errors"] = cleanup_errors
        (output / "result.json").write_text(json.dumps(report, indent=2) + "\n")
        signal.signal(signal.SIGTERM, previous)
    print(json.dumps(report, indent=2))
    return 0 if report["test_passed"] and report["cleanup_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
