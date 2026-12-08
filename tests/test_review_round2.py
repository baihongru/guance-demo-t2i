import base64
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from acceptance import TaskFailed, wait_for_task, main as acceptance_main
from ops.config import ROOT, LABEL, PROJECT, load, acceptance_timeout
from ops.commands import Project, SECRET_VERSION
from acceptance_support import install_release, DEPLOYED, write_binding


class SecretRolloutTests(unittest.TestCase):
    def setUp(self):
        config, images = load(ROOT / "deploy/config.example.json")
        self.project = Project(config, images)
        self.secret = {
            "metadata": {"uid": "secret-uid", "resourceVersion": "2"},
            "data": {
                k: base64.b64encode(v.encode()).decode()
                for k, v in {
                    "APP_PASSWORD": "test-private-password",
                    "WORKER_TOKEN": "test-private-token",
                }.items()
            },
        }
        self.profile_secret = {
            "kind": "Secret", "metadata": {"name": "t2i-profile-access", "uid": "profile-uid", "resourceVersion":"1", "labels": {LABEL: PROJECT}},
            "data": {"PROFILE_READ_TOKEN": base64.b64encode(b"test-private-profile-token").decode()},
        }
        self.objects = [
            {
                "kind": "Deployment",
                "metadata": {"name": n, "uid": n+"-uid", "labels": {LABEL: PROJECT}},
                "spec": {
                    "replicas": 1,
                    "selector": {"matchLabels": {"app": n}},
                    "template": {"metadata": {}, "spec": {}},
                },
            }
            for n in ("api", "worker-a", "worker-b", "redis", "frontend", "profile")
        ]
        self.live = {o["metadata"]["name"]: copy.deepcopy(o) for o in self.objects}
        for name in ("api", "worker-a", "worker-b", "profile"):
            self.live[name]["spec"]["template"]["metadata"]["annotations"] = {
                SECRET_VERSION: "secret-uid:1"
            }
        self.events = []

    def get(self, kind, name, **kwargs):
        if kind == "Secret":
            return copy.deepcopy(self.profile_secret if name == "t2i-profile-access" else self.secret)
        return copy.deepcopy(self.live.get(name))

    def apply(self, objects):
        for obj in objects:
            self.events.append(("apply", obj["metadata"]["name"]))
            self.live[obj["metadata"]["name"]] = copy.deepcopy(obj)

    def kubectl(self, *args, **kwargs):
        if "--dry-run=server" in args:
            import types
            return types.SimpleNamespace(stdout=kwargs["input"])
        if args[0] == "scale":
            self.live[args[1].split("/")[1]]["spec"]["replicas"] = int(args[2].split("=")[1])
        self.events.append(args)
        return subprocess.CompletedProcess(
            args, 0, stdout="pod/old" if args[0] == "get" else ""
        )

    def deploy(self, model=None):
        with patch.object(self.project, "get", side_effect=self.get), patch.object(
            self.project,
            "objects",
            side_effect=lambda **kw: copy.deepcopy(self.objects),
        ), patch.object(self.project, "apply", side_effect=self.apply), patch.object(
            self.project, "kubectl", side_effect=self.kubectl
        ), patch.object(
            self.project, "namespace"
        ), patch.object(
            self.project, "model", side_effect=model
        ), patch.object(
            self.project, "verify_credentials"
        ) as verified, patch.object(
            self.project, "release", return_value={}
        ), patch(
            "ops.commands.write_json"
        ) as save:
            with patch("ops.commands.coordinate"), patch.object(self.project, "owned_pods", return_value=[]), patch.object(
                self.project, "wait_for_scale"), patch.object(self.project, "deployed_images"), patch("ops.commands.check_images"):
                self.project.deploy()
            verified.assert_called_once_with(
                {
                    "APP_PASSWORD": "test-private-password",
                    "WORKER_TOKEN": "test-private-token",
                }
            )
            serialized = json.dumps(self.live) + json.dumps(save.call_args.args[1])
            self.assertNotIn("test-private-", serialized)

    def test_version_change_stops_consumers_then_updates_and_verifies(self):
        self.deploy()
        scales = [e for e in self.events if e[0] == "scale"]
        self.assertEqual(
            scales,
            [
                ("scale", "deployment/" + n, "--replicas=0")
                for n in ("worker-a", "worker-b", "api", "profile")
            ],
        )
        self.assertLess(max(i for i,e in enumerate(self.events) if e[0]=="scale"),
                        min(i for i,e in enumerate(self.events) if e[0]=="apply"))
        for name in ("api", "worker-a", "worker-b", "profile"):
            self.assertEqual(
                self.live[name]["spec"]["template"]["metadata"]["annotations"][
                    SECRET_VERSION
                ],
                "secret-uid:2",
            )
        self.assertNotIn(
            "annotations", self.live["frontend"]["spec"]["template"]["metadata"]
        )
        self.events.clear()
        self.deploy()
        self.assertFalse(any(e[0] == "scale" for e in self.events))
        # Recreated same-name Secret also updates consumers even with the same RV.
        self.secret["metadata"]["uid"] = "replacement"
        self.events.clear()
        self.deploy()
        self.assertEqual(len([e for e in self.events if e[0] == "scale"]), 4)

    def test_concurrent_rotation_is_rejected_before_stopping(self):
        def rotate():
            self.secret["metadata"]["resourceVersion"] = "3"

        with self.assertRaisesRegex(ValueError, "Secret changed"):
            self.deploy(model=rotate)
        self.assertEqual(self.events, [])

    def test_probe_only_transmits_credentials_on_stdin_to_both_workers(self):
        with patch.object(self.project, "kubectl") as kubectl, patch.object(self.project, "get", side_effect=lambda kind,name:name), patch.object(self.project, "owned_pods", side_effect=lambda name:[{"metadata":{"name":name+"-pod"}}]):
            credentials = {
                "APP_PASSWORD": "private-password",
                "WORKER_TOKEN": "private-token",
            }
            self.project.verify_credentials(credentials)
        self.assertEqual(len(kubectl.call_args_list), 2)
        for call, name in zip(kubectl.call_args_list, ("worker-a", "worker-b")):
            self.assertEqual(call.args[:4], ("exec", "-i", "pod/" + name + "-pod", "--"))
            self.assertNotIn("private-password", str(call.args))
            self.assertEqual(
                json.loads(call.kwargs["input"])["WORKER_TOKEN"], "private-token"
            )


class AcceptanceBudgetTests(unittest.TestCase):
    def test_extended_configuration_drives_both_make_acceptance_paths(self):
        config, images = load(ROOT / "deploy/config.example.json")
        config["application"].update(queue_timeout="45m", execution_timeout_ms=1200000)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(config))
            config, _ = load(path)
            self.assertEqual(acceptance_timeout(config), 3965)
            project = Project(config, images, runtime=directory)
            install_release(project)
            with patch.object(
                project, "deployed_images", return_value=DEPLOYED
            ), patch.object(
                project, "credentials", return_value={"APP_PASSWORD": "private"}
            ), patch.object(
                project, "verify_cleanup", return_value={}
            ), patch(
                "ops.commands.run"
            ) as run:

                def http(args, **kwargs):
                    write_binding(project, kwargs["env"], "a" * 32)
                    Path(args[args.index("--output") + 1]).write_text(
                        json.dumps({"task_id": "a" * 32})
                    )

                run.side_effect = http
                project.verify()
                args = run.call_args.args[0]
                self.assertEqual(args[args.index("--task-timeout-seconds") + 1], "3965")

                def browser(args, **kwargs):
                    write_binding(project, kwargs["env"], "a" * 32)
                    Path(kwargs["env"]["T2I_EVIDENCE_PATH"]).write_text(
                        json.dumps({"passed": True, "task_id": "a" * 32})
                    )

                run.side_effect = browser
                project.verify(browser=True)
                self.assertEqual(
                    run.call_args.kwargs["env"]["T2I_TASK_TIMEOUT_SECONDS"], "3965"
                )

    def test_task_after_ten_minutes_succeeds_with_configured_budget(self):
        client = Mock()
        client.request.side_effect = [
            {"task_id": "task", "status": "queued"},
            {"task_id": "task", "status": "running"},
            {"task_id": "task", "status": "succeeded"},
        ]
        running = Mock()
        with patch("acceptance.time.monotonic", side_effect=[0, 601, 1200]), patch(
            "acceptance.time.sleep"
        ):
            self.assertEqual(wait_for_task(client, "task", 3965)["status"], "succeeded")

    def test_failure_and_wait_timeout_keep_distinct_evidence_and_task_identity(self):
        for status, error, phase in [
            ("queued", TimeoutError, "acceptance-timeout"),
            ("failed", TaskFailed, "task-failed"),
        ]:
            with self.subTest(
                status=status
            ), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "acceptance.json"
                client = Mock()
                cookie = Mock()
                cookie.has_nonstandard_attr.return_value = True
                client.jar = [cookie]
                client.request.side_effect = [
                    None,
                    {},
                    {"username": "user"},
                    {"task_id": "a" * 32},
                    {"task_id": "a" * 32, "status": status},
                ]
                with patch("acceptance.Client", return_value=client), patch.dict(
                    "os.environ",
                    {
                        "APP_USERNAME": "user",
                        "APP_PASSWORD": "private",
                        "T2I_TARGET_BINDING": "{}",
                    },
                ), patch(
                    "sys.argv",
                    [
                        "acceptance",
                        "--output",
                        str(path),
                        "--task-timeout-seconds",
                        "1",
                    ],
                ), patch(
                    "acceptance.time.monotonic", side_effect=[0, 2]
                ):
                    with self.assertRaises(error):
                        acceptance_main()
                report = json.loads(path.read_text())
                self.assertEqual(report["phase"], phase)
                self.assertEqual(report["task_id"], "a" * 32)
                self.assertFalse(report["passed"])
                self.assertFalse(
                    any(
                        call.args[1:2] == ("DELETE",)
                        for call in client.request.call_args_list
                    )
                )


if __name__ == "__main__":
    unittest.main()
