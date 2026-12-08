import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from ops.config import ROOT, load
from ops.commands import Project
from ops.runtime import RunRecord, read_json, write_json, clean_cache, migrate_runtime


from acceptance_support import install_release, DEPLOYED, write_binding


class RuntimeLayoutTests(unittest.TestCase):
    def setUp(self):
        self.config, self.images = load(ROOT / "deploy/config.example.json")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runtime = Path(self.temp.name)

    def test_missing_explicit_configuration_never_falls_back(self):
        for name in (".local/config.json", "typo.json"):
            with self.assertRaisesRegex(ValueError, "Configuration does not exist"):
                load(self.runtime / name)
        self.assertEqual(self.config.source, str(ROOT / "deploy/config.example.json"))
        self.assertEqual(len(self.config.source_sha256), 64)

    def test_test_build_cannot_overwrite_formal_artifact_or_log(self):
        config = copy.deepcopy(self.config)
        config["build"]["registry"] = "local/test-only"
        formal = Project(config, self.images, runtime=self.runtime)
        artifact = "sha256:" + "a" * 64
        counter = [0]

        def build(args, **kwargs):
            counter[0] += 1
            Path(args[args.index("--iidfile") + 1]).write_text(artifact)
            kwargs["stdout"].write("build " + str(counter[0]))

        with patch("ops.commands.run", side_effect=build), patch.object(
            Project, "image_id", return_value=artifact
        ):
            formal.build("frontend")
            state = formal.state_path.read_bytes()
            record = read_json(formal.state_path)["frontend"]
            log = Path(record["build_log"])
            log_before = log.read_bytes()
            test = Project(
                config,
                self.images,
                runtime=self.runtime,
                state_path=self.runtime / "runs/ui/release.json",
            )
            test.build("frontend", output_dir=self.runtime / "runs/ui/build")
        self.assertEqual(formal.state_path.read_bytes(), state)
        self.assertEqual(log.read_bytes(), log_before)
        self.assertNotEqual(
            read_json(test.state_path)["frontend"]["build_log"], str(log)
        )
        self.assertTrue(read_json(record["build_record"])["passed"])

    def test_credential_failure_gets_new_record_and_latest_never_reuses_success(self):
        project = Project(self.config, self.images, runtime=self.runtime)
        with RunRecord("verify", self.config, runtime=self.runtime) as previous:
            pass
        old = previous.path.read_bytes()
        with patch.object(
            project, "credentials", side_effect=ValueError("credentials unavailable")
        ):
            with self.assertRaisesRegex(ValueError, "credentials unavailable"):
                project.verify()
        records = list((self.runtime / "runs").glob("*/run.json"))
        self.assertEqual(len(records), 2)
        latest = read_json(next((self.runtime / "state/latest").glob("verify-*.json")))
        failed = read_json(self.runtime / latest["record"])
        self.assertFalse(failed["passed"])
        self.assertEqual(failed["phase"], "credentials")
        self.assertEqual(failed["target"]["namespace"], "t2i")
        self.assertEqual(failed["configuration"]["path"], self.config.source)
        self.assertIsNotNone(failed["source"]["sha256"])
        self.assertIsNotNone(failed["finished_at"])
        self.assertEqual(previous.path.read_bytes(), old)
        self.assertNotIn("passed", latest)

    def test_distinct_targets_keep_independent_acceptance_evidence(self):
        deployed = DEPLOYED
        for namespace in ("east", "west"):
            config = copy.deepcopy(self.config)
            config["cluster"].update(context="explicit", namespace=namespace)
            path = self.runtime / (namespace + ".json")
            path.write_text(json.dumps(config))
            config, _ = load(path)
            project = Project(config, self.images, runtime=self.runtime)
            install_release(project)

            def child(args, **kwargs):
                write_binding(project, kwargs["env"], namespace)
                write_json(
                    args[args.index("--output") + 1],
                    {"task_id": namespace, "file_cleanup_verified": False},
                )

            with patch.object(
                project,
                "credentials",
                return_value={"APP_PASSWORD": "secret-test-value"},
            ), patch.object(
                project, "deployed_images", return_value=deployed
            ), patch.object(
                project,
                "verify_cleanup",
                return_value={"redis_purged": True, "directory_absent": True},
            ), patch(
                "ops.commands.run", side_effect=child
            ):
                project.verify()
        records = [read_json(p) for p in (self.runtime / "runs").glob("*/run.json")]
        self.assertEqual({r["target"]["namespace"] for r in records}, {"east", "west"})
        self.assertTrue(
            all(r["passed"] and r["deployed_images"] == deployed for r in records)
        )
        self.assertEqual(
            len(list((self.runtime / "state/latest").glob("verify-*.json"))), 2
        )
        self.assertNotIn("secret-test-value", json.dumps(records))

    def test_cleanup_and_migration_preserve_state_backups_and_original_evidence(self):
        for name in (
            "cache/ops-venv/bin/python",
            "cache/go-build/data",
            "release.json",
            "runs/old/run.json",
            "backups/source.tar.gz",
            "review/config.json",
        ):
            p = self.runtime / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("preserved-" + name)
        migrate_runtime(self.runtime)
        self.assertEqual(
            (self.runtime / "state/release.json").read_bytes(),
            (self.runtime / "release.json").read_bytes(),
        )
        (self.runtime / "state/release.json").write_text("new state")
        migrate_runtime(self.runtime)
        clean_cache(self.runtime)
        self.assertFalse((self.runtime / "cache").exists())
        self.assertEqual((self.runtime / "state/release.json").read_text(), "new state")
        for name in (
            "release.json",
            "runs/old/run.json",
            "backups/source.tar.gz",
            "review/config.json",
        ):
            self.assertEqual((self.runtime / name).read_text(), "preserved-" + name)


if __name__ == "__main__":
    unittest.main()
