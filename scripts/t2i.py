"""Project operations. Public interface: Makefile; no implicit environment selection."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from ops.config import COMPONENTS, ROOT, load, public_rum_config
from ops.commands import Project, run
from ops.runtime import RUNTIME, CACHE, STATE, RunRecord, migrate_runtime, clean_cache


def frontend_checks(log):
    options = {"stdout": log, "stderr": subprocess.STDOUT}
    run(["node", "--test", "tests/browser_wait.test.cjs", "frontend/tests/studio.test.js",
         "frontend/tests/rum.test.js", "frontend/tests/funnel.test.js"], **options)
    run(["npm", "--prefix", "frontend", "run", "build"], **options)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action")
    parser.add_argument("--config", default="deploy/config.local.json")
    parser.add_argument("--mode", choices=("http","browser","profile","rum"), default="http")
    parser.add_argument("--credentials-action", choices=("ensure","import","push"), default="ensure")
    parser.add_argument("--rum-mode", default="all", choices=["all", "live", "disabled", "init-failure", "report-failure"])
    parser.add_argument(
        "--component", default="all", choices=["all", *COMPONENTS]
    )
    args = parser.parse_args()
    os.chdir(ROOT)
    action = args.action
    if action == "init":
        from ops.credentials import initialize
        initialize()
        print("Deployment files ready in deploy/")
        return
    if action == "migrate-runtime":
        migrate_runtime()
        return
    if action == "clean-cache":
        clean_cache()
        return
    if action == "setup":
        if sys.version_info < (3, 11) or not shutil.which("kubectl"):
            raise ValueError("setup requires Python 3.11+ and kubectl with Kustomize")
        CACHE.mkdir(parents=True, exist_ok=True)
        if not (CACHE / "ops-venv/bin/python").exists():
            run([sys.executable, "-m", "venv", CACHE / "ops-venv"])
        run(
            [
                CACHE / "ops-venv/bin/python",
                "-m",
                "pip",
                "install",
                "--only-binary=:all:",
                "--require-hashes",
                "-r",
                "scripts/requirements.lock",
            ]
        )
        return
    if action == "setup-dev":
        run([CACHE / "ops-venv/bin/python", "-m", "pip", "install", "--only-binary=:all:",
             "--require-hashes", "-r", "scripts/test-requirements.lock"])
        run(["npm", "ci"])
        run(["npm", "--prefix", "frontend", "ci"])
        return
    if action == "browser-install":
        run(["node", "node_modules/playwright/cli.js", "install", "chromium"])
        return
    if action == "build-frontend-assets":
        run(["npm", "--prefix", "frontend", "run", "build"])
        return
    if action == "snapshot":
        run([sys.executable, "scripts/snapshot.py", STATE / "source-manifest.json"])
        return
    if action == "test-rum":
        with RunRecord(action) as record:
            with (record.directory / "output.log").open("w") as log:
                run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_rum_config.py", "-v"],
                    stdout=log, stderr=subprocess.STDOUT)
                run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_rum_funnel.py", "-v"],
                    stdout=log, stderr=subprocess.STDOUT)
                run(["node", "--check", "scripts/rum_browser.cjs"], stdout=log, stderr=subprocess.STDOUT)
                run(["node", "--check", "scripts/browser.cjs"], stdout=log, stderr=subprocess.STDOUT)
                frontend_checks(log)
        return
    if action == "test":
        with RunRecord("test") as record:
            with (record.directory / "output.log").open("w") as log:

                def checked(args, **kwargs):
                    return run(args, stdout=log, stderr=subprocess.STDOUT, **kwargs)

                env = {
                    **{k: v for k, v in os.environ.items() if not k.startswith("OTEL_")},
                    "OTEL_SDK_DISABLED": "true",
                    "GOCACHE": str(CACHE / "go-build"),
                    "GOMODCACHE": str(CACHE / "go-mod"),
                }
                checked(["go", "version"], env=env)
                checked(["go", "mod", "verify"], env=env)
                checked(["go", "test", "-mod=readonly", "-race", "./..."], env=env)
                checked(
                    [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
                )
                checked(
                    [
                        sys.executable,
                        "-m",
                        "unittest",
                        "discover",
                        "-s",
                        "worker/tests",
                        "-v",
                    ],
                    env={
                        **{
                            k: v for k, v in os.environ.items() if k != "REDIS_TEST_URL" and not k.startswith("OTEL_")
                        },
                        "PYTHONPATH": str(ROOT / "worker"),
                    },
                )
                frontend_checks(log)
        return

    config, images = load(args.config, action)
    if action in ("test-api", "test-ui", "test-worker-integration"):
        with RunRecord(action, config, target={"kind": "local-docker"}) as record:
            output = record.directory
            if action == "test-api":
                command = [
                    sys.executable,
                    "scripts/api_faults.py",
                    "--redis-image",
                    images["redis"],
                    "--output",
                    output,
                ]
            else:
                script = (
                    "scripts/test_ui.py"
                    if action == "test-ui"
                    else "scripts/test_worker_integration.py"
                )
                command = [sys.executable, script, args.config, output]
            record.update(base_images=images, python_optimize=sys.flags.optimize)
            try:
                with (output / "output.log").open("w") as log:
                    run(
                        command,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        env={
                            **{k: v for k, v in os.environ.items() if not k.startswith("OTEL_")},
                            "OTEL_SDK_DISABLED": "true",
                            "GOCACHE": str(CACHE / "go-build"),
                            "GOMODCACHE": str(CACHE / "go-mod"),
                        },
                    )
            finally:
                from ops.runtime import read_json

                record.update(checks=read_json(output / "result.json"))
        return
    project = Project(config, images)
    if action == "render":
        print(project.rendered())
        return
    if action == "dev-frontend":
        d = config["development"]
        run(
            ["npm", "--prefix", "frontend", "run", "dev"],
            env={
                **os.environ,
                "T2I_FRONTEND_HOST": d["frontend_host"],
                "T2I_FRONTEND_PORT": str(d["frontend_port"]),
                "T2I_API_TARGET": d["api_target"],
                "T2I_PUBLIC_RUM_CONFIG": json.dumps(public_rum_config(config)),
            },
        )
        return
    if action == "forward":
        project.forward()
    elif action in ("worker-wheels", "update-worker-lock"):
        project.wheels(update=action == "update-worker-lock")
    elif action == "build":
        project.build(args.component)
    elif action == "publish":
        project.publish(args.component)
    elif action == "migrate-queues":
        project.migrate_queues()
    elif action == "deploy":
        project.deploy()
    elif action == "release":
        project.build()
        project.publish()
        project.deploy()
    elif action in ("start", "stop", "restart"):
        from ops.coordination import coordinate
        with coordinate(project, action):
            project.lifecycle(action)
    elif action in ("storage", "prepare", "credentials"):
        from ops.credentials import manage
        from ops.coordination import coordinate
        if action == "storage":
            project.storage()
            return
        if action == "prepare":
            project.release("worker", published=True)
            project.storage()
        with coordinate(project, action):
            manage(project, args.credentials_action if action == "credentials" else "ensure")
            if action == "prepare":
                project.model(copy=True)
    elif action in ("model-check", "model-import"):
        project.model(copy=action == "model-import")
    elif action == "model-download":
        project.download_model()
    elif action == "verify" and args.mode == "rum":
        modes = ("live", "disabled", "init-failure", "report-failure") if args.rum_mode == "all" else (args.rum_mode,)
        for mode in modes:
            project.verify(browser=True, rum_mode=mode)
    elif action == "verify" and args.mode == "profile":
        project.verify(browser=True, rum_mode="live" if config["rum"]["enabled"] else None, profile=True)
    elif action == "verify":
        if args.mode == "http":
            project.verify_groups()
        else:
            project.verify(browser=True)
    elif action == "inspect":
        from ops.config import LABEL, PROJECT
        for kind in ("deployments", "services", "persistentvolumeclaims"):
            project.kubectl("get", kind, "-l", LABEL + "=" + PROJECT, "-o", "wide")
    elif action == "sync":
        from ops.sync import sync

        sync(config)
    else:
        raise ValueError("Unknown action " + action)


if __name__ == "__main__":
    try:
        main()
    except (
        ValueError,
        FileNotFoundError,
        TimeoutError,
        subprocess.SubprocessError,
    ) as error:
        # kubectl secret payloads are passed by stdin and are never printed here.
        print("Operation failed: " + str(error), file=sys.stderr)
        sys.exit(1)
