import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from ops.config import ROOT, LABEL, PROJECT, load
from ops.commands import Project, write_json, read_json
from cleanup import wait_for_cleanup
from acceptance_support import install_release, DEPLOYED, write_binding

A = "sha256:" + "a" * 64
B = "sha256:" + "b" * 64


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        config, images = load(ROOT / "deploy/config.example.json")
        config["build"]["registry"] = "localhost:5001/review"
        self.project = Project(config, images)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project.state_path = Path(self.temp.name) / "release.json"
        self.record = {
            "image": "localhost:5001/review/api:build",
            "source": "source",
            "build_id": A,
            "artifact_id": A,
        }
        write_json(self.project.state_path, {"api": self.record})

    def test_retagged_build_is_rejected_before_any_push(self):
        with patch("ops.commands.component_hash", return_value="source"), patch.object(
            self.project, "image_id", return_value=B
        ), patch("ops.commands.run") as run:
            with self.assertRaisesRegex(ValueError, "no longer"):
                self.project.publish("api")
            run.assert_not_called()
        self.assertNotIn("digest", read_json(self.project.state_path)["api"])

    def test_publish_anchors_to_artifact_and_verifies_registry_digest(self):
        self.project.config["build"]["engine"] = "nerdctl"
        self.record["build_id"] = B  # manifest ID differs from inspect's config ID
        write_json(self.project.state_path, {"api": self.record})
        commands = []

        def run(args, **kwargs):
            commands.append(args)
            if args[1:3] == ["image", "inspect"]:
                return subprocess.CompletedProcess(
                    args, 0, stdout=json.dumps(["localhost:5001/review/api@" + B])
                )
            return subprocess.CompletedProcess(args, 0, stdout="")

        with patch("ops.commands.component_hash", return_value="source"), patch.object(
            self.project, "image_id", return_value=A
        ) as inspect, patch("ops.commands.run", side_effect=run):
            self.project.publish("api")
        self.assertEqual(commands[0][1:3], ["tag", self.record["image"]])
        push = next(c for c in commands if c[1] == "push")
        self.assertIn(":publish-", push[2])
        self.assertNotEqual(push[2], self.record["image"])
        self.assertTrue(
            any(
                c[1] == "pull" and c[-1] == "localhost:5001/review/api@" + B
                for c in commands
            )
        )
        self.assertIn(
            (B,),
            [x.args for x in inspect.call_args_list],
        )
        result = read_json(self.project.state_path)["api"]
        self.assertEqual(result["published_artifact_id"], A)
        self.assertEqual(result["digest"], "localhost:5001/review/api@" + B)

    def test_build_id_must_resolve_to_recorded_config_before_tagging(self):
        self.record["build_id"] = B
        write_json(self.project.state_path, {"api": self.record})
        with patch("ops.commands.component_hash", return_value="source"), patch.object(
            self.project, "image_id", side_effect=lambda ref: B if ref == B else A
        ), patch("ops.commands.run") as run:
            with self.assertRaisesRegex(ValueError, "Build ID no longer"):
                self.project.publish("api")
            run.assert_not_called()

    def test_source_tag_race_is_rejected_after_copy_before_push(self):
        commands = []
        with patch("ops.commands.component_hash", return_value="source"), patch.object(
            self.project,
            "image_id",
            side_effect=lambda ref: B if ":publish-" in ref else A,
        ), patch(
            "ops.commands.run", side_effect=lambda args, **kw: commands.append(args)
        ):
            with self.assertRaisesRegex(ValueError, "Publication reference changed"):
                self.project.publish("api")
        self.assertTrue(any(c[1] == "tag" for c in commands))
        self.assertFalse(any(c[1] == "push" for c in commands))
        self.assertNotIn("digest", read_json(self.project.state_path)["api"])

    def test_wrong_registry_artifact_does_not_get_registered(self):
        def identity(reference):
            return B if "@sha256:" in reference else A

        def run(args, **kwargs):
            return subprocess.CompletedProcess(
                args,
                0,
                stdout=(
                    json.dumps(["localhost:5001/review/api@" + B])
                    if args[1:3] == ["image", "inspect"]
                    else ""
                ),
            )

        with patch("ops.commands.component_hash", return_value="source"), patch.object(
            self.project, "image_id", side_effect=identity
        ), patch("ops.commands.run", side_effect=run):
            with self.assertRaisesRegex(ValueError, "does not identify"):
                self.project.publish("api")
        self.assertNotIn("digest", read_json(self.project.state_path)["api"])

    def test_legacy_records_and_unbound_publications_require_rebuild_or_publish(self):
        del self.record["artifact_id"]
        write_json(self.project.state_path, {"api": self.record})
        with patch("ops.commands.component_hash", return_value="source"):
            with self.assertRaisesRegex(ValueError, "immutable identity"):
                self.project.release("api")
            self.record.update(
                artifact_id=A, digest="repo@" + B, published_artifact_id=B
            )
            write_json(self.project.state_path, {"api": self.record})
            with self.assertRaisesRegex(ValueError, "not bound"):
                self.project.release("api", published=True)


class ConfigurationAndCleanupTests(unittest.TestCase):
    def test_model_probe_uses_its_own_small_configured_budget(self):
        config, images = load(ROOT / "deploy/config.example.json")
        project = Project(config, images)
        config["resources"]["model_check"]["requests"]["cpu"] = "25m"
        created = []

        def kubectl(*args, **kwargs):
            if args[0] == "create":
                created.append(json.loads(kwargs["input"]))
            return subprocess.CompletedProcess(args, 0, stdout="")

        pvc = {
            "kind": "PersistentVolumeClaim",
            "metadata": {"name": "models", "labels": {LABEL: PROJECT}},
        }
        with patch.object(
            project, "release", return_value={"worker": {"digest": "repo@" + A}}
        ), patch.object(project, "get", return_value=pvc), patch.object(
            project, "kubectl", side_effect=kubectl
        ):
            project.model()
        container = created[0]["spec"]["containers"][0]
        self.assertEqual(container["resources"], config["resources"]["model_check"])
        self.assertNotEqual(container["resources"], config["resources"]["worker"])
        self.assertTrue(container["volumeMounts"][0]["readOnly"])
        self.assertEqual(created[0]["spec"]["securityContext"]["runAsUser"], 65532)

    def test_cleanup_requires_both_persistence_and_physical_absence(self):
        for state in (
            {"redis_purged": True, "directory_absent": False},
            {"redis_purged": False, "directory_absent": True},
        ):
            with self.assertRaises(TimeoutError):
                wait_for_cleanup(lambda: state, timeout=0)
        states = iter(
            [
                {"redis_purged": False, "directory_absent": False},
                {"redis_purged": True, "directory_absent": False},
                {"redis_purged": True, "directory_absent": True},
            ]
        )
        self.assertTrue(
            wait_for_cleanup(lambda: next(states), interval=0)["directory_absent"]
        )

    def test_migration_refuses_running_writers_before_mutation(self):
        config, images = load(ROOT / "deploy/config.example.json")
        project = Project(config, images)
        deployment = {
            "kind": "Deployment",
            "metadata": {"name": "api", "labels": {LABEL: PROJECT}},
            "spec": {"replicas": 1},
        }
        with patch.object(project, "get", return_value=deployment), patch.object(
            project, "kubectl"
        ) as kubectl:
            with self.assertRaisesRegex(ValueError, "Stop API"):
                project.migrate_queues()
            kubectl.assert_not_called()

    def test_group_constraints_match_services(self):
        config, _ = load(ROOT / "deploy/config.example.json")
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.json"
            for name in ["active", "expiry", "cleanup", "dead", "a", "group-b"]:
                config["application"]["groups"] = [name, "other"]
                path.write_text(json.dumps(config))
                load(path)
            for name in ["", "-a", "a-", "a:b", "A", "a" * 64]:
                config["application"]["groups"] = [name, "other"]
                path.write_text(json.dumps(config))
                with self.assertRaises(ValueError):
                    load(path)


class AcceptanceEntryTests(unittest.TestCase):
    def test_http_success_does_not_report_full_success_when_cleanup_times_out(self):
        config, images = load(ROOT / "deploy/config.example.json")
        project = Project(config, images)
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            project.runtime = runtime
            project.state_path = runtime / "state/release.json"

            def http_test(args, **kwargs):
                write_binding(project, kwargs["env"], "a" * 32)
                write_json(
                    Path(args[args.index("--output") + 1]),
                    {
                        "task_id": "a" * 32,
                        "delete_and_partial_response": True,
                        "file_cleanup_verified": False,
                    },
                )

            install_release(project)
            with patch.object(
                project, "deployed_images", return_value=DEPLOYED
            ), patch.object(
                project, "credentials", return_value={"APP_PASSWORD": "test-only"}
            ), patch(
                "ops.commands.run", side_effect=http_test
            ), patch.object(
                project, "verify_cleanup", side_effect=TimeoutError("PNG still exists")
            ):
                with self.assertRaises(TimeoutError):
                    project.verify()
            report = read_json(next((runtime / "runs").glob("*/run.json")))
            self.assertFalse(report["passed"])
            self.assertFalse(report["business"]["file_cleanup_verified"])
            self.assertEqual(report["business"]["task_id"], "a" * 32)
            self.assertEqual(report["error"]["message"], "PNG still exists")
