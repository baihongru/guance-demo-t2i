import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from ops.config import ROOT, load, public_rum_config
from ops.commands import Project, component_hash
from ops.render import render


class RumConfigTests(unittest.TestCase):
    def setUp(self):
        self.config, self.images = load(ROOT / "deploy/config.example.json")
        self.config["rum"].update(enabled=True, applicationId="test-app",
                                  clientToken="public-test-token", site="https://rum.example.test")

    def test_public_config_is_runtime_only_and_rolls_only_frontend(self):
        with tempfile.TemporaryDirectory() as directory:
            def objects():
                return Project._yaml_objects(render(self.config, self.images, {}, directory))

            before = objects()
            old_hash = component_hash("frontend", self.config, self.images)
            self.config["rum"]["version"] = "2.0.0"
            after = objects()
            self.assertEqual(component_hash("frontend", self.config, self.images), old_hash)
            public = next(o for o in after if o["kind"] == "ConfigMap" and "rum-config.json" in o["data"])
            self.assertEqual(json.loads(public["data"]["rum-config.json"]), self.config["rum"])
            self.assertNotIn("application_secret", public["data"]["rum-config.json"])
            for old, new in zip([o for o in before if o["kind"] == "Deployment"],
                                [o for o in after if o["kind"] == "Deployment"]):
                if old["metadata"]["name"] == "frontend":
                    self.assertNotEqual(old["spec"]["template"], new["spec"]["template"])
                    volume = next(v for v in new["spec"]["template"]["spec"]["volumes"] if v["name"] == "public-config")
                    self.assertEqual(volume["configMap"]["name"], public["metadata"]["name"])
                else:
                    self.assertEqual(old, new)
            self.config["rum"]["enabled"] = False
            self.assertEqual(public_rum_config(self.config), {"enabled": False})

    def test_invalid_public_config_rejected_before_deploy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            for change in ({"site": "https://user:secret@example.test"}, {"site": "https://example.test/?token=x"},
                           {"clientToken": ""}, {"sessionSampleRate": 101}, {"enabled": "false"},
                           {"traceType": "unknown"}, {"serverSecret": "never-public"}):
                config = copy.deepcopy(self.config)
                config["rum"].update(change)
                path.write_text(json.dumps(config))
                with self.subTest(change=change), self.assertRaises(ValueError):
                    load(path)
            self.config["rum"].update(sessionSampleRate=0, sessionReplaySampleRate=0)
            path.write_text(json.dumps(self.config))
            self.assertEqual(load(path)[0]["rum"]["sessionSampleRate"], 0)
