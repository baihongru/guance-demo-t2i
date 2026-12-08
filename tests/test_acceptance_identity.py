import copy
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from acceptance import Client, png_check
from api_faults import png_image
from ops.config import ROOT, LABEL, PROJECT, digest, load
from ops.commands import Project
from ops.runtime import read_json, write_json
from task_binding import FIELDS, bind_target, validate_binding
from acceptance_support import install_release, DEPLOYED


class AcceptanceIdentityTests(unittest.TestCase):
    def setUp(self):
        self.config, self.images = load(ROOT / "deploy/config.example.json")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runtime = Path(self.temp.name)
        self.project = Project(self.config, self.images, runtime=self.runtime)
        self.task = {
            "task_id": "a" * 32,
            "prompt": "unique test prompt",
            "created_ms": 123456,
            "group_id": "group-a",
        }
        self.persisted = {
            **self.task,
            "created_ms": "123456",
            "owner": "demo",
            "status": "succeeded",
            "image_ready": "true",
        }

    def resource(self, kind, name, **kwargs):
        return {
            "kind": "Deployment",
            "metadata": {
                "name": name,
                "uid": name + "-uid",
                "labels": {LABEL: PROJECT},
            },
        }

    def test_unknown_or_different_task_never_becomes_target_proof(self):
        rows = [[False] * len(FIELDS)]
        for key, value in [
            ("task_id", "b" * 32),
            ("owner", "other"),
            ("created_ms", "999"),
            ("group_id", "group-b"),
            ("prompt", "another prompt"),
            ("status", "failed"),
            ("image_ready", False),
        ]:
            row = {**self.persisted, key: value}
            rows.append([row[k] for k in FIELDS])
        with patch.object(self.project, "get", side_effect=self.resource), patch.object(
            self.project, "kubectl"
        ) as kubectl:
            for row in rows:
                kubectl.return_value = subprocess.CompletedProcess(
                    [], 0, stdout=json.dumps(row)
                )
                with self.assertRaisesRegex(ValueError, "missing or mismatched"):
                    self.project.bind_task(self.task)
            kubectl.return_value = subprocess.CompletedProcess(
                [], 0, stdout=json.dumps([self.persisted[k] for k in FIELDS])
            )
            proof = self.project.bind_task(self.task)
            validate_binding(proof, self.task["task_id"], self.project.target, "demo")
            self.assertEqual(
                proof["deployment_uids"], {"api": "api-uid", "redis": "redis-uid"}
            )
            proof["run_id"] = "old-run"
            with self.assertRaises(ValueError):
                validate_binding(
                    proof,
                    self.task["task_id"],
                    self.project.target,
                    "demo",
                    "current-run",
                )

    def test_absence_without_predeletion_proof_cannot_pass_cleanup(self):
        with patch.object(self.project, "kubectl") as kubectl, patch.object(
            self.project, "get"
        ) as get:
            with self.assertRaisesRegex(ValueError, "absence is not cleanup"):
                self.project.verify_cleanup(self.task["task_id"])
            kubectl.assert_not_called()
            get.assert_not_called()

    def test_successful_foreign_business_report_does_not_release_acceptance(self):
        for browser in (False, True):
            with self.subTest(browser=browser):

                def child(args, **kwargs):
                    path = (
                        kwargs["env"]["T2I_EVIDENCE_PATH"]
                        if browser
                        else args[args.index("--output") + 1]
                    )
                    write_json(path, {"task_id": self.task["task_id"], "passed": True})

                install_release(self.project)
                with patch.object(
                    self.project,
                    "credentials",
                    return_value={"APP_PASSWORD": "private"},
                ), patch.object(
                    self.project, "deployed_images", return_value=DEPLOYED
                ), patch(
                    "ops.commands.run", side_effect=child
                ), patch.object(
                    self.project, "verify_cleanup"
                ) as cleanup:
                    with self.assertRaisesRegex(ValueError, "No matching pre-deletion"):
                        self.project.verify(browser=browser)
                    cleanup.assert_not_called()
        for path in (self.runtime / "runs").glob("*/run.json"):
            self.assertFalse(read_json(path)["passed"])

    def test_config_change_cannot_retarget_the_child_binding(self):
        path = self.runtime / "config.json"
        path.write_text(json.dumps(self.config))
        config, _ = load(path)
        specification = {
            "config_path": str(path),
            "config_sha256": config.source_sha256,
            "effective_sha256": digest(config),
            "run_id": "run",
            "output": str(self.runtime / "proof.json"),
        }
        config["cluster"]["namespace"] = "another"
        path.write_text(json.dumps(config))
        with patch.dict(
            os.environ, {"T2I_TARGET_BINDING": json.dumps(specification)}
        ), patch.object(Project, "bind_task") as bind:
            with self.assertRaisesRegex(ValueError, "configuration changed"):
                bind_target(self.task)
            bind.assert_not_called()
        self.assertFalse((self.runtime / "proof.json").exists())

    def test_secure_cookie_configuration_and_browser_origin_constraints(self):
        path = self.runtime / "config.json"
        for public, acceptance, valid in [
            ("http://studio.test", "http://localhost:18088", True),
            ("https://studio.test", "http://localhost:18088", False),
            ("https://studio.test", "https://studio.test", True),
            ("https://studio.test", "https://alias.test", True),
        ]:
            config = copy.deepcopy(self.config)
            config["cluster"]["public_origin"] = public
            config["acceptance"]["base_url"] = acceptance
            path.write_text(json.dumps(config))
            if valid:
                load(path)
            else:
                with self.assertRaisesRegex(ValueError, "Secure session cookies"):
                    load(path)
        project = Project(*load(path), runtime=self.runtime)
        with patch.object(project, "credentials") as credentials:
            with self.assertRaisesRegex(ValueError, "must equal public_origin"):
                project.verify(browser=True)
            credentials.assert_not_called()

    def test_png_and_http_validation_survive_optimization(self):
        # Explicit checks in the real acceptance module must work under -O/-OO too.
        code = """
import io,sys
from unittest.mock import Mock
from acceptance import png_check,Client
from api_faults import png_image
image=png_image()
if png_check(image)['width'] != 256: raise RuntimeError('valid PNG rejected')
for invalid in (b'', b'garbage', image[:-3], image[:20]+bytes([image[20]^1])+image[21:], image+b'trailing'):
    try: png_check(invalid)
    except ValueError: pass
    else: raise RuntimeError('invalid PNG accepted under optimization')
client=Client('https://studio.test')
response=io.BytesIO(b'{}');response.status=503;response.headers={'Content-Type':'application/json'}
client.opener=Mock();client.opener.open.return_value=response
try: client.request('/api/me')
except ValueError: pass
else: raise RuntimeError('unexpected HTTP status accepted')
"""
        for level in ("1", "2"):
            subprocess.run(
                [sys.executable, "-c", code],
                cwd=ROOT,
                env={
                    **os.environ,
                    "PYTHONPATH": str(ROOT / "scripts"),
                    "PYTHONOPTIMIZE": level,
                },
                capture_output=True,
                text=True,
                check=True,
            )


if __name__ == "__main__":
    unittest.main()
