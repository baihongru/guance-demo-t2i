"""Local Vue + production Nginx + Go API + Redis test; inference is a PNG fixture.

Uses only a local Docker Unix socket, isolated containers and ephemeral credentials.
"""

import json
import http.client
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from api_faults import require_local_docker, command, available_port, wait_until, png_image
from ops.config import ROOT, load, public_rum_config
from ops.commands import Project
from ops.runtime import CACHE


def check_unexposed(opener, url):
    try:
        with opener.open(url, timeout=5):
            raise ValueError("Unexpected route exposed")
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise ValueError(
                "Route isolation check requires 404, got " + str(error.code)
            ) from error


def main():
    config, images = load(sys.argv[1])
    require_local_docker()
    name = "t2i-ui-" + uuid.uuid4().hex[:10]
    output = Path(sys.argv[2])
    config["build"].update(
        engine="docker",
        registry="local/t2i-ui",
        tag=name,
        platform="linux/amd64",
        buildkit_host="",
    )
    project = Project(config, images, state_path=output / "release.json")
    containers = []
    network = None
    worker = None
    stop = threading.Event()
    errors = []
    cleanup = []
    report = {
        "inference": "PNG fixture; no diffusion model invoked",
        "checks": {},
        "passed": False,
    }

    def interrupted(*_):
        raise KeyboardInterrupt("Interrupted")

    previous = signal.signal(signal.SIGTERM, interrupted)

    def create(args, env=None):
        cid = (
            command("docker", "create", "--label", "t2i.test=" + name, *args)
            if env is None
            else subprocess.check_output(
                ["docker", "create", "--label", "t2i.test=" + name, *args],
                cwd=ROOT,
                env=env,
                text=True,
            ).strip()
        )
        containers.append(cid)
        command("docker", "start", cid)
        return cid

    try:
        project.build("frontend", output_dir=output / "build")
        image = project.release("frontend")["frontend"]["image"]
        report["frontend_image"] = command(
            "docker", "image", "inspect", image, "--format", "{{.Id}}"
        )
        binary = output / "api"
        with (output / "build-api.log").open("w") as log:
            subprocess.run(
                ["go", "build", "-mod=readonly", "-o", str(binary), "./cmd/api"],
                cwd=ROOT,
                env={
                    **os.environ,
                    "GOOS": "linux",
                    "GOARCH": "amd64",
                    "CGO_ENABLED": "0",
                    "GOCACHE": str(CACHE / "go-build"),
                    "GOMODCACHE": str(CACHE / "go-mod"),
                },
                stdout=log,
                stderr=subprocess.STDOUT,
                check=True,
                timeout=300,
            )
        network = command(
            "docker", "network", "create", "--label", "t2i.test=" + name, name
        )
        redis = create(
            [
                "--network",
                name,
                "--network-alias",
                "redis",
                "--memory",
                "256m",
                "--cpus",
                "0.5",
                images["redis"],
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
            ]
        )

        def redis_cli(*args):
            return command("docker", "exec", redis, "redis-cli", "--raw", *args)

        def ready_redis():
            if not (redis_cli("ping") == "PONG"):
                raise AssertionError(
                    'Integration check failed: redis_cli("ping") == "PONG"'
                )

        wait_until(ready_redis, "UI Redis")
        api_port, front_port = available_port(), available_port()
        base = f"http://127.0.0.1:{front_port}"
        api_base = f"http://127.0.0.1:{api_port}"
        password, token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        environment = {
            "APP_USERNAME": "ui-test",
            "APP_PASSWORD": password,
            "WORKER_TOKEN": token,
            "REDIS_URL": "redis://redis:6379/0",
            "PUBLIC_ORIGIN": base,
            "LISTEN_ADDR": ":8080",
            "DATA_DIR": "/data",
            "CLEANUP_INTERVAL": "100ms",
            "WORKER_GROUPS": "group-a,group-b",
            "QUEUE_TIMEOUT": "30m",
            "TASK_RETENTION": "168h",
            "MAX_ACTIVE_TASKS": "8",
            "TRUSTED_PROXY_CIDRS": "",
        }
        args = [
            "--platform",
            "linux/amd64",
            "--network",
            name,
            "--network-alias",
            "api",
            "--publish",
            f"127.0.0.1:{api_port}:8080",
            "--read-only",
            "--user",
            "65532:65532",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--memory",
            "256m",
            "--cpus",
            "0.5",
            "--tmpfs",
            "/data:uid=65532,gid=65532",
            "--tmpfs",
            "/tmp:uid=65532,gid=65532",
            "--mount",
            f"type=bind,src={binary},dst=/test-api,readonly",
            "--entrypoint",
            "/test-api",
        ]
        for key in environment:
            args += ["--env", key]
        api = create(args + [image], env={**os.environ, **environment})
        config['rum'].update(enabled=True, applicationId='t2i-test', clientToken='public-test-token', site='https://rum.example.test')
        public = output / 'rum-config.json'
        public.write_text(json.dumps(public_rum_config(config)))
        public.chmod(0o644)
        frontend = create(
            [
                "--platform",
                "linux/amd64",
                "--network",
                name,
                "--publish",
                f"127.0.0.1:{front_port}:8080",
                "--read-only",
                "--user",
                "65532:65532",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--memory",
                "128m",
                "--cpus",
                "0.5",
                "--tmpfs",
                "/tmp:uid=65532,gid=65532",
                "--env",
                "API_UPSTREAM=api:8080",
                "--mount",
                f"type=bind,src={public},dst=/etc/t2i-public/rum-config.json,readonly",
                image,
            ]
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def ready():
            try:
                with opener.open(base + "/readyz", timeout=5) as response:
                    if not (response.status == 204):
                        raise AssertionError(
                            "Integration check failed: response.status == 204"
                        )
            except (http.client.HTTPException, OSError) as error:
                raise urllib.error.URLError(str(error)) from error

        wait_until(ready, "frontend reverse proxy", timeout=60)

        fixture_id = secrets.token_hex(16)

        def fixture():
            try:
                while not stop.wait(0.2):
                    for key in redis_cli("KEYS", "task:*").splitlines():
                        if redis_cli("HGET", key, "status") != "queued":
                            continue
                        ident = key.removeprefix("task:")
                        now = str(int(time.time() * 1000))
                        if (
                            redis_cli(
                                "EVAL",
                                (ROOT / "contracts/claim.lua").read_text(),
                                "2",
                                key,
                                "tasks:active",
                                ident,
                                fixture_id,
                                now,
                                "60000",
                                "60000",
                            )
                            != "1"
                        ):
                            continue
                        if stop.wait(2):
                            return
                        request = urllib.request.Request(
                            api_base + "/internal/tasks/" + ident + "/image",
                            png_image(),
                            method="PUT",
                            headers={
                                "Authorization": "Bearer " + token,
                                "X-Worker-ID": fixture_id,
                                "Content-Type": "image/png",
                            },
                        )
                        with opener.open(request, timeout=10) as response:
                            if not (response.status == 204):
                                raise AssertionError(
                                    "Integration check failed: response.status == 204"
                                )
                        if not (
                            redis_cli(
                                "EVAL",
                                (ROOT / "contracts/finish.lua").read_text(),
                                "2",
                                key,
                                "tasks:active",
                                ident,
                                fixture_id,
                                str(int(time.time() * 1000)),
                                "succeeded",
                                "",
                                "2",
                            )
                            == "1"
                        ):
                            raise AssertionError("Integration check failed: redis_cli(")
            except Exception as error:
                errors.append(type(error).__name__ + ": " + str(error))

        worker = threading.Thread(target=fixture)
        worker.start()
        env = {
            **os.environ,
            "BASE_URL": base,
            "APP_USERNAME": "ui-test",
            "APP_PASSWORD": password,
            "T2I_TEST_FIXTURE": "1",
            "T2I_TASK_TIMEOUT_SECONDS": "30",
            "T2I_EVIDENCE_PATH": str(output / "browser.json"),
            "T2I_SCREENSHOT": str(output / "studio.png"),
        }
        env.pop("T2I_TEST_PROFILE", None)
        if config["development"]["browser_executable"]:
            env["CHROME_PATH"] = config["development"]["browser_executable"]
        subprocess.run(["node", "tests/profile_ui.cjs"], cwd=ROOT, env=env, check=True, timeout=90)
        report["profile_selection_and_viewer_fixture"] = True
        report['checks'] = {}
        for mode in ('enabled', 'disabled', 'init-failure', 'report-failure'):
            env.update(T2I_RUM_MODE=mode, T2I_RUM_CONFIG=json.dumps(public_rum_config(config)),
                       T2I_EVIDENCE_PATH=str(output / (mode + '.json')))
            with (output / (mode + ".log")).open("w") as log:
                browser = subprocess.Popen(
                    ["node", "scripts/browser.cjs"],
                    cwd=ROOT,
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                try:
                    deadline = time.monotonic() + 120
                    while browser.poll() is None:
                        if errors:
                            raise RuntimeError("Inference fixture failed: " + str(errors))
                        if time.monotonic() > deadline:
                            raise TimeoutError("Browser test exceeded 120 seconds")
                        time.sleep(0.2)
                    if browser.returncode:
                        raise RuntimeError("Browser test failed; see browser.log")
                finally:
                    try:
                        os.killpg(browser.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    try:
                        browser.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        os.killpg(browser.pid, signal.SIGKILL)
                        browser.wait(timeout=5)
            report['checks'][mode] = json.loads((output / (mode + '.json')).read_text())
            if not report['checks'][mode].get('passed'):
                raise ValueError('RUM browser mode did not pass: ' + mode)
        if errors:
            raise RuntimeError("Inference fixture failed: " + str(errors))
        # The public frontend exposes no worker upload route; the API has no UI files.
        for url in (
            base + "/internal/tasks/x/image",
            api_base + "/",
            api_base + "/index.html",
        ):
            check_unexposed(opener, url)
        report["checks"]["proxy_boundary"] = True
        report["passed"] = True
    except BaseException as error:
        report["error"] = type(error).__name__ + ": " + str(error)
        if error.__cause__:
            report["cause"] = str(error.__cause__)
    finally:
        if errors:
            report["fixture_errors"] = errors
        stop.set()
        if worker:
            worker.join(35)
        for cid in reversed(containers):
            try:
                with (output / (cid[:12] + ".log")).open("w") as log:
                    subprocess.run(
                        ["docker", "logs", cid],
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        timeout=10,
                    )
                command("docker", "rm", "-f", "-v", cid)
            except Exception as error:
                cleanup.append(str(error))
        if network:
            try:
                command("docker", "network", "rm", network)
            except Exception as error:
                cleanup.append(str(error))
        # The unique test tag is the only image eligible for removal.
        if "frontend_image" in report:
            try:
                command("docker", "image", "rm", image)
            except Exception as error:
                cleanup.append(str(error))
        (output / "api").unlink(missing_ok=True)
        signal.signal(signal.SIGTERM, previous)
        report["cleanup_passed"] = not cleanup
        if cleanup:
            report["cleanup_errors"] = cleanup
        (output / "result.json").write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report, indent=2))
        print("Evidence: " + str(output))
    return 0 if report["passed"] and report["cleanup_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
