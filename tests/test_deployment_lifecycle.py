"""Deployment regressions that must fail before changing a target cluster."""
import base64
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from ops.commands import Project
from ops.config import ROOT, load
from ops.credentials import EXAMPLE, manage, private_write
from ops.source import inventory
from ops.verification import check_images
from acceptance_support import DEPLOYED, install_release


class DeploymentContracts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config, self.images = load(ROOT / "deploy/config.example.json")
        self.project = Project(self.config, self.images, runtime=self.root / "runtime")

    def test_api_parameter_changes_only_api_config_reference(self):
        from ops.render import render
        def pods(directory):
            path = render(self.config, self.images, {}, self.root / directory)
            return {o["metadata"]["name"]:o["spec"]["template"]
                    for o in Project._yaml_objects(path) if o["kind"] == "Deployment"}
        original = pods("initial")
        self.config["application"]["max_active"] += 1
        changed = pods("updated")
        self.assertEqual([n for n in changed if original[n] != changed[n]], ["api"])

    def test_interrupted_restart_restores_original_live_counts(self):
        from ops.commands import SERVICES
        from types import SimpleNamespace
        counts = dict(self.config["replicas"], frontend=3)
        counts["worker-b"] = 0
        live = {n:{"kind":"Deployment","metadata":{"uid":n,"name":n},
                   "spec":{"replicas":v,"template":{"spec":{}}}} for n,v in counts.items()}
        project = self.project
        project.lease = SimpleNamespace(journal=None, update=lambda: None)
        project.get = lambda kind,name: {"metadata":{"uid":name}} if kind=="pvc" else live[name]
        project.ownership = Mock()
        project.owned_pods = Mock(return_value=[])
        def scale(verb, target, size):
            live[target.split("/")[1]]["spec"]["replicas"] = int(size.split("=")[1])
        project.kubectl = scale
        project.wait_for_scale = Mock(side_effect=RuntimeError("rollout interrupted"))
        with self.assertRaisesRegex(RuntimeError, "rollout interrupted"):
            project.lifecycle("restart")
        self.assertEqual(project.lease.journal["counts"], counts)
        self.assertEqual(live["frontend"]["spec"]["replicas"], 0)
        project.wait_for_scale = Mock()
        project.lifecycle("restart")
        self.assertEqual({n:live[n]["spec"]["replicas"] for n in SERVICES}, counts)
        self.assertIsNone(project.lease.journal)

    def test_http_summary_requires_both_configured_groups(self):
        from types import SimpleNamespace
        def evidence(group):
            return SimpleNamespace(path=self.root/group, data={"deployed_images": DEPLOYED,
                "source":{"sha256":"fixture"}, "configuration":{}, "business":{"group":group}})
        self.project.verify = Mock(side_effect=[evidence("group-a"), evidence("group-a"), evidence("group-b")])
        self.project.verify_groups()
        self.assertEqual(self.project.verify.call_count, 3)
        self.project.verify = Mock(return_value=evidence("group-b"))
        with self.assertRaisesRegex(ValueError, "group-a"):
            self.project.verify_groups()

    def test_api_duration_contract(self):
        path = self.root / "config.json"
        for case in json.loads((ROOT / "internal/config/testdata/durations.json").read_text()):
            self.config["application"]["queue_timeout"] = case["value"]
            path.write_text(json.dumps(self.config))
            with self.subTest(value=case["value"]):
                if case["valid"]:
                    load(path)
                else:
                    with self.assertRaisesRegex(ValueError, "queue_timeout"):
                        load(path)

    def test_invalid_final_env_precedes_first_cluster_operation(self):
        fake = self.root / "kubectl"
        original = shutil.which("kubectl")
        # Feed a bad final manifest through the actual Make render/deploy dispatcher.
        fake.write_text(
            "#!/bin/sh\n"
            'if test "$1" != kustomize; then touch "$T2I_WRITE"; exit 9; fi\n'
            '"$REAL_KUBECTL" "$@" | sed \'s/$(K8S_NAMESPACE_NAME)/$(UNDECLARED)/g\'\n'
        )
        fake.chmod(0o755)
        target = self.root / "repo"
        files = inventory(ROOT)
        for entry in files:
            path = target / entry["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / entry["path"], path)
        cfg = target / "deploy/config.local.json"
        self.config["cluster"]["context"] = "example"
        cfg.write_text(json.dumps(self.config))
        with patch("ops.commands.ROOT", target):
            project = Project(self.config, self.images, runtime=target / ".runtime")
            install_release(project)
        env = {**os.environ, "PATH": str(self.root) + ":" + os.environ["PATH"],
               "REAL_KUBECTL":original, "T2I_WRITE":str(self.root / "cluster-call")}
        for command in ("render", "deploy"):
            result = subprocess.run(["make", command, "OPS_PYTHON="+sys.executable], cwd=target,
                                    env=env, text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("UNDECLARED", result.stderr)
            self.assertFalse((self.root / "cluster-call").exists())
        self.assertEqual(list((target/".runtime/runs").rglob("deployment.yaml")), [])

    def test_multi_replica_identity_and_stopped_precondition(self):
        releases = install_release(self.project)
        live = copy.deepcopy(DEPLOYED)
        frontend = live["frontend"]
        frontend["pods"].append(copy.deepcopy(frontend["pods"][0]))
        frontend["pods"][1]["uid"] = "second"
        frontend["replicas"] = 2
        check_images(releases, live)
        frontend["pods"][1]["containers"][0]["ready"] = False
        with self.assertRaisesRegex(ValueError, "ready"):
            check_images(releases, live)
        frontend.update(pods=[], replicas=0)
        check_images(releases, live)
        with self.assertRaisesRegex(ValueError, "online frontend"):
            check_images(releases, live, required=["frontend"])

    def test_local_credential_retry_and_explicit_import(self):
        path = self.root/"secrets.local.json"
        private_write(path, EXAMPLE.read_bytes(), create=True)
        cluster = {}
        self.project.get = lambda _, name: cluster.get(name)
        self.project.kubectl = Mock(return_value=subprocess.CompletedProcess([], 1))
        with self.assertRaisesRegex(ValueError, "failed"):
            manage(self.project, "ensure", path)
        generated = path.read_bytes()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        def write(verb, *args, **kw):
            obj = json.loads(kw["input"])
            obj.setdefault("data", {}).update({k:base64.b64encode(v.encode()).decode() for k,v in obj.pop("stringData", {}).items()})
            cluster[obj["metadata"]["name"]] = obj
            return subprocess.CompletedProcess([], 0)
        self.project.kubectl.side_effect = write
        manage(self.project, "ensure", path)
        self.assertEqual(path.read_bytes(), generated)
        cluster["t2i-profile-access"]["data"]["PROFILE_READ_TOKEN"] = base64.b64encode(b"x"*32).decode()
        with self.assertRaisesRegex(ValueError, "differs"):
            manage(self.project, "ensure", path)
        self.assertEqual(path.read_bytes(), generated)
        manage(self.project, "import", path)
        self.assertEqual(json.loads(path.read_text())["PROFILE_READ_TOKEN"], "x"*32)
        self.assertFalse(any("local.json" in f["path"] for f in inventory(self.root)))
