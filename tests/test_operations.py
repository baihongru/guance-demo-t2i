import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from ops.config import ROOT, LABEL, PROJECT, load
from ops.commands import Project, component_hash
from ops.render import render
from ops.source import inventory
from ops.sync import REMOTE


class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.config, self.images = load(ROOT / "deploy/config.example.json")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_generated_configuration_is_consumed_by_every_component(self):
        c = self.config
        c["cluster"].update(
            namespace="testing",
            application_secret="credentials",
            node_port=31001,
            trusted_proxy_cidrs=["10.0.0.0/24"],
        )
        c["application"].update(
            username="alice", groups=["east", "west"], inference_steps=7
        )
        c["resources"]["frontend"]["limits"]["memory"] = "64Mi"
        objects = Project._yaml_objects(render(c, self.images, {}, self.root))

        def get(kind, name):
            return next(
                o
                for o in objects
                if o["kind"] == kind and o["metadata"]["name"] == name
            )

        env = next(o for o in objects if o["kind"] == "ConfigMap" and "WORKER_GROUPS" in o["data"])["data"]
        self.assertEqual(env["WORKER_GROUPS"], "east,west")
        self.assertNotIn("INFERENCE_STEPS", env)
        self.assertTrue(any(o.get("data", {}).get("INFERENCE_STEPS") == "7" for o in objects))
        self.assertEqual(env["TRUSTED_PROXY_CIDRS"], "10.0.0.0/24")
        self.assertNotIn("PROFILE_URL", env)
        for name in ("api", "profile", "worker-a", "worker-b"):
            container = get("Deployment", name)["spec"]["template"]["spec"]["containers"][0]
            urls = [e["value"] for e in container["env"] if e["name"] == "PROFILE_URL"]
            self.assertEqual(urls, ["http://profile:8081"] if name.startswith("worker-") else [])
        self.assertNotIn("APP_PASSWORD", env)
        for obj in objects:
            self.assertEqual(obj["metadata"]["namespace"], "testing")
            self.assertEqual(obj["metadata"]["labels"][LABEL], PROJECT)
        api = get("Deployment", "api")["spec"]["template"]["spec"]
        self.assertEqual(len(api["containers"][0]["envFrom"]), 1)
        self.assertNotIn("secretRef", api["containers"][0]["envFrom"][0])
        secret_env = {
            x["name"]: x["valueFrom"]["secretKeyRef"]
            for x in api["containers"][0]["env"]
            if "secretKeyRef" in x.get("valueFrom", {})
        }
        self.assertEqual(
            secret_env,
            {
                k: {"name": "credentials", "key": k}
                for k in ("APP_PASSWORD", "WORKER_TOKEN")
            },
        )
        for name, group in [("worker-a", "east"), ("worker-b", "west")]:
            env = get("Deployment", name)["spec"]["template"]["spec"]["containers"][0][
                "env"
            ]
            self.assertEqual(
                next(e["value"] for e in env if e["name"] == "GROUP_ID"), group
            )
            self.assertEqual(
                next(
                    e["valueFrom"]["secretKeyRef"]["name"]
                    for e in env
                    if e["name"] == "WORKER_TOKEN"
                ),
                "credentials",
            )
        self.assertEqual(get("Service", "api")["spec"]["type"], "ClusterIP")
        self.assertEqual(
            get("Service", "frontend")["spec"]["ports"][0]["nodePort"], 31001
        )
        self.assertEqual(get("Service", "profile")["spec"]["ports"][0]["nodePort"], c["cluster"]["profile_node_port"])
        frontend = get("Deployment", "frontend")["spec"]["template"]["spec"]
        self.assertEqual(
            frontend["containers"][0]["resources"]["limits"]["memory"], "64Mi"
        )
        self.assertFalse(frontend["automountServiceAccountToken"])
        self.assertTrue(
            frontend["containers"][0]["securityContext"]["readOnlyRootFilesystem"]
        )
        self.assertEqual(
            get("Deployment", "redis")["spec"]["template"]["spec"]["containers"][0][
                "image"
            ],
            self.images["redis"],
        )

    def test_configuration_rejects_unknown_fields_and_unpinned_images(self):
        path = self.root / "config.json"
        for edit in (
            lambda c: c.update(typo=1),
            lambda c: c["build"]["base_images"].update(node="node:latest"),
            lambda c: c["cluster"].update(node_port=True),
            lambda c: c["cluster"].update(profile_node_port=True),
            lambda c: c["cluster"].update(profile_node_port=c["cluster"]["node_port"]),
            lambda c: c["cluster"].update(profile_public_origin=c["cluster"]["public_origin"]),
            lambda c: c["cluster"].update(public_origin="http://example.test", profile_public_origin="http://EXAMPLE.test:80"),
            lambda c: c["cluster"].update(public_origin="https://example.test:443", profile_public_origin="https://example.test") or c["acceptance"].update(base_url="https://example.test"),
            lambda c: c["cluster"].update(profile_public_origin="http://user:secret@host"),
        ):
            c = copy.deepcopy(self.config)
            edit(c)
            path.write_text(json.dumps(c))
            with self.assertRaises(ValueError):
                load(path)

    def test_source_excludes_secrets_data_and_nested_build_outputs(self):
        for name in [
            "main.go",
            ".git",
            "frontend/.git",
            ".env.production",
            "frontend/.env.local",
            ".local/config.json",
            ".runtime/log",
            "models/model.bin",
            "frontend/node_modules/a/index.js",
            "frontend/dist/app.js",
        ]:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("content")
        self.assertEqual([x["path"] for x in inventory(self.root)], ["main.go"])
        (self.root / "linked").symlink_to(
            self.root / "models", target_is_directory=True
        )
        with self.assertRaises(ValueError):
            inventory(self.root)

    def test_sync_preserves_runtime_and_rejects_racing_source_changes(self):
        root = self.root
        (root / "old.txt").write_text("before")
        (root / "old-dir").mkdir()
        (root / "old-dir/child").write_text("before")
        (root / "manifest.json").write_text("source metadata")
        (root / ".local").mkdir()
        (root / ".local/config.json").write_text("private")
        (root / "models").mkdir()
        (root / "models/weights").write_text("keep")
        before = inventory(root)
        stage = root / ".runtime/cache/incoming-check"
        (stage / "source").mkdir(parents=True)
        (stage / "source/new.txt").write_text("after")
        (stage / "source/old.txt").mkdir()
        (stage / "source/old.txt/child").write_text("file to directory")
        (stage / "source/old-dir").write_text("directory to file")
        manifest = inventory(stage / "source")
        (stage / "manifest.json").write_text(json.dumps(manifest))
        (stage / "before.json").write_text(json.dumps(before))
        (root / "old.txt").write_text("concurrent edit")
        result = subprocess.run(
            [sys.executable, "-", "apply", "check"],
            input=REMOTE,
            text=True,
            cwd=root,
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Target changed", result.stderr)
        self.assertEqual((root / "old.txt").read_text(), "concurrent edit")
        (root / "old.txt").write_text("before")
        subprocess.run(
            [sys.executable, "-", "apply", "check"],
            input=REMOTE,
            text=True,
            cwd=root,
            capture_output=True,
            check=True,
        )
        self.assertEqual(inventory(root), manifest)
        self.assertEqual(
            (root / ".runtime/backups/sync/check/source/old.txt").read_text(), "before"
        )
        self.assertEqual(
            (root / ".runtime/backups/sync/check/source/manifest.json").read_text(),
            "source metadata",
        )
        self.assertEqual((root / ".local/config.json").read_text(), "private")
        self.assertEqual((root / "models/weights").read_text(), "keep")
        self.assertEqual(
            json.loads((root / ".runtime/state/synced-source.json").read_text()), manifest
        )

    def test_ownership_requires_explicit_adoption_for_existing_unlabelled_resource(
        self,
    ):
        project = Project(self.config, self.images)
        obj = {
            "kind": "PersistentVolumeClaim",
            "metadata": {"name": "models", "uid": "actual-uid"},
        }
        with self.assertRaises(ValueError):
            project.ownership(obj)
        obj["metadata"]["labels"] = {LABEL: "another-project"}
        with self.assertRaises(ValueError):
            project.ownership(obj)

    def test_cluster_context_is_required_and_always_explicit(self):
        project = Project(self.config, self.images)
        with patch("ops.commands.run") as run:
            with self.assertRaises(ValueError):
                project.get("pods")
            run.assert_not_called()
            self.config["cluster"]["context"] = "chosen"
            project.kubectl("get", "pods")
            self.assertEqual(
                run.call_args.args[0][:5],
                ["kubectl", "--context", "chosen", "--namespace", "t2i"],
            )

    def test_stop_and_start_keep_pvc_identity_and_only_scale_expected_deployments(self):
        project = Project(self.config, self.images)
        calls = []

        def get(kind, name):
            if kind == "pvc":
                return {"metadata": {"uid": name + "-uid"}}
            return {
                "kind": "Deployment",
                "metadata": {"name": name, "uid": name, "labels": {LABEL: PROJECT}},
                "spec": {"replicas":0, "selector": {"matchLabels": {"app": name}}, "template": {"spec": {}}},
            }

        def kubectl(*args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, stdout="")

        with patch.object(project, "get", side_effect=get), patch.object(
            project, "kubectl", side_effect=kubectl
        ):
            with patch.object(project, "owned_pods", return_value=[]), patch.object(project, "wait_for_scale") as wait:
                project.lifecycle("stop")
                project.lifecycle("start")
                self.assertEqual(wait.call_count, 6)
        scales = [c for c in calls if c[0] == "scale"]
        self.assertEqual(len(scales), 12)
        self.assertEqual(scales[0], ("scale", "deployment/frontend", "--replicas=0"))
        self.assertEqual(scales[6], ("scale", "deployment/redis", "--replicas=1"))
        self.assertIn(("scale", "deployment/profile", "--replicas=0"), scales)
        self.assertIn(("scale", "deployment/profile", "--replicas=1"), scales)
        self.assertFalse(any(c[0] in ("delete", "apply") for c in calls))

    def test_frontend_change_does_not_invalidate_api_build(self):
        files = [
            {"path": "frontend/src/App.vue", "sha256": "before", "mode": 420},
            {"path": "cmd/api/main.go", "sha256": "unchanged", "mode": 420},
        ]
        with patch("ops.commands.inventory", return_value=files):
            api = component_hash("api", self.config, self.images)
            frontend = component_hash("frontend", self.config, self.images)
            files[0]["sha256"] = "after"
            self.assertEqual(api, component_hash("api", self.config, self.images))
            self.assertNotEqual(
                frontend, component_hash("frontend", self.config, self.images)
            )
