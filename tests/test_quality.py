import ast
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from ops.config import ROOT, load
from ops.commands import Project
from ops.runtime import read_json, write_json
from ops.verification import check_images
from acceptance_support import DEPLOYED, install_release, write_binding
from acceptance import main as acceptance_main
from api_faults import png_image


class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Project(
            *load(ROOT / "deploy/config.example.json"), runtime=self.temp.name
        )
        self.releases = install_release(self.project)

    def test_mismatched_stale_or_unready_images_rejected(self):
        check_images(self.releases, DEPLOYED)
        for name in ("api", "worker-a", "worker-b", "frontend"):
            for kind in (
                "deployment",
                "pod",
                "runtime",
                "missing",
                "unready",
                "rollout",
            ):
                live = copy.deepcopy(DEPLOYED)
                item = live[name]
                if kind == "deployment":
                    item["declared"] = ["wrong@sha256:" + "0" * 64]
                if kind == "pod":
                    item["pods"][0]["declared"] = ["old:tag"]
                if kind == "runtime":
                    item["pods"][0]["containers"][0]["image_id"] = "sha256:" + "0" * 64
                if kind == "missing":
                    item["pods"] = []
                if kind == "unready":
                    item["pods"][0]["containers"][0]["ready"] = False
                if kind == "rollout":
                    item["settled"] = False
                with self.subTest(name=name, kind=kind), self.assertRaises(ValueError):
                    check_images(self.releases, live)
        records = copy.deepcopy(self.releases)
        records["api"]["source"] = "old"
        write_json(self.project.state_path, records)
        with self.assertRaisesRegex(ValueError, "stale build"):
            self.project.release(published=True)

    def test_entry_refuses_wrong_initial_image_before_business(self):
        wrong = copy.deepcopy(DEPLOYED)
        wrong["frontend"]["declared"] = ["old"]
        with patch.object(
            self.project, "credentials", return_value={"APP_PASSWORD": "private"}
        ), patch.object(self.project, "deployed_images", return_value=wrong), patch(
            "ops.commands.run"
        ) as run:
            with self.assertRaisesRegex(ValueError, "does not match candidate"):
                self.project.verify()
            run.assert_not_called()

    def test_entry_rechecks_version_and_publication_after_business(self):
        for change in ("none", "generation", "restart", "publication", "source"):
            with self.subTest(change=change):
                final = copy.deepcopy(DEPLOYED)
                if change == "generation":
                    final["api"]["generation"] += 1
                if change == "restart":
                    final["worker-b"]["pods"][0]["containers"][0]["restart_count"] += 1

                finished = [False]

                def child(args, **kwargs):
                    finished[0] = True
                    write_binding(self.project, kwargs["env"], "a" * 32)
                    write_json(args[args.index("--output") + 1], {"task_id": "a" * 32})
                    if change == "publication":
                        changed = copy.deepcopy(self.releases)
                        changed["api"]["digest"] = "local/api@sha256:" + "f" * 64
                        write_json(self.project.state_path, changed)

                install_release(self.project)
                # Source change is represented at the frozen inventory boundary; do not modify the real checkout.
                import ops.commands as commands

                real_inventory = commands.inventory
                with patch.object(
                    self.project,
                    "credentials",
                    return_value={"APP_PASSWORD": "private"},
                ), patch.object(
                    self.project, "deployed_images", side_effect=[DEPLOYED, final]
                ), patch.object(
                    self.project, "verify_cleanup", return_value={}
                ), patch(
                    "ops.commands.run", side_effect=child
                ), patch(
                    "ops.commands.inventory",
                    side_effect=lambda root: (
                        []
                        if change == "source" and finished[0]
                        else real_inventory(root)
                    ),
                ):
                    if change == "none":
                        self.project.verify()
                    else:
                        with self.assertRaisesRegex(
                            ValueError, "changed during acceptance"
                        ):
                            self.project.verify()
        records = [
            read_json(p) for p in (Path(self.temp.name) / "runs").glob("*/run.json")
        ]
        self.assertEqual(sum(r["passed"] for r in records), 1)


class AcceptanceRaceTests(unittest.TestCase):
    def test_fast_completion_and_running_transition_never_trigger_early_delete(self):
        for states in (["succeeded"], ["running", "succeeded"]):
            with self.subTest(states=states), tempfile.TemporaryDirectory() as folder:
                ident = "a" * 32
                initial = {
                    "task_id": ident,
                    "created_ms": 123,
                    "group_id": "group-a",
                    "prompt": "test",
                    "status": "queued",
                }
                terminal = {
                    **initial,
                    "status": "succeeded",
                    "duration_seconds": 1,
                    "image_url": f"/api/tasks/{ident}/image",
                }
                client = Mock()
                cookie = Mock()
                cookie.has_nonstandard_attr.return_value = True
                client.jar = [cookie]
                pending = iter(states)
                logged_in = False
                deleted = False
                bound = False
                events = []

                def binding(task):
                    nonlocal bound
                    bound = True
                    events.append("bind")
                    return {"verified": True}

                def request(path, method="GET", body=None, expected=200):
                    nonlocal logged_in, deleted
                    if path == "/api/login":
                        logged_in = True
                        return {}
                    if path == "/api/logout":
                        logged_in = False
                        return None
                    if path == "/api/me":
                        return {"username": "demo"} if logged_in else None
                    if path == "/api/tasks":
                        return initial if method == "POST" else [terminal]
                    if method == "DELETE":
                        self.assertTrue(bound)
                        self.assertEqual(expected, 202)
                        deleted = True
                        events.append("delete")
                        return None
                    if deleted:
                        self.assertEqual(expected, 404)
                        return None
                    if path.endswith("/image"):
                        return png_image()
                    return {**terminal, "status": next(pending)}

                client.request.side_effect = request
                path = Path(folder) / "report.json"
                with patch("acceptance.Client", return_value=client), patch(
                    "task_binding.bind_target", side_effect=binding
                ), patch("acceptance.time.sleep"), patch.dict(
                    os.environ,
                    {
                        "APP_USERNAME": "demo",
                        "APP_PASSWORD": "private",
                        "T2I_TARGET_BINDING": "{}",
                    },
                ), patch.object(
                    sys,
                    "argv",
                    [
                        "acceptance",
                        "--output",
                        str(path),
                        "--task-timeout-seconds",
                        "60",
                    ],
                ), patch(
                    "sys.stdout", new=io.StringIO()
                ):
                    acceptance_main()
                self.assertEqual(events, ["bind", "delete"])
                self.assertEqual(read_json(path)["phase"], "http-complete")
                self.assertNotIn("running_delete_rejected", read_json(path))


class OptimizedEntryTests(unittest.TestCase):
    def test_real_result_checks_under_all_optimization_levels(self):
        code = """
import io,urllib.error
from unittest.mock import Mock
from test_worker_integration import validate_result
from test_ui import check_unexposed
for status,log in [('1','Ran 1 test in 1s\\nFAILED (failures=1)'),('0','Ran 1 test in 1s\\nOK (skipped=1)'),('0','Ran 0 tests in 1s\\nOK'),('0','garbage')]:
 try: validate_result(status,log)
 except ValueError: pass
 else: raise RuntimeError('invalid worker result passed')
if validate_result('0','Ran 18 tests in 2s\\nOK\\n')!=18: raise RuntimeError('valid result failed')
for status in [401,403,500,503]:
 opener=Mock();opener.open.side_effect=urllib.error.HTTPError('http://local',status,'test',{},io.BytesIO())
 try: check_unexposed(opener,'http://local')
 except ValueError: pass
 else: raise RuntimeError('wrong HTTP status passed')
opener=Mock();opener.open.side_effect=urllib.error.HTTPError('http://local',404,'test',{},io.BytesIO())
check_unexposed(opener,'http://local')
"""
        for level in ("0", "1", "2"):
            subprocess.run(
                [sys.executable, "-c", code],
                env={
                    **os.environ,
                    "PYTHONPATH": str(ROOT / "scripts"),
                    "PYTHONOPTIMIZE": level,
                },
                check=True,
                capture_output=True,
                text=True,
            )
        for name in ("test_worker_integration.py", "test_ui.py", "acceptance.py"):
            self.assertFalse(
                any(
                    isinstance(n, ast.Assert)
                    for n in ast.walk(ast.parse((ROOT / "scripts" / name).read_text()))
                ),
                name,
            )
