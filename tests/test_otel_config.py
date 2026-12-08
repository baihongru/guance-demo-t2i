"""Probe configuration stays native YAML and survives the common Make render path."""
import copy
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from ops.config import ROOT, load
from ops.commands import Project, component_hash
from ops.render import render, template_text
from otel_acceptance import trace_context_expected


class OTelConfigTests(unittest.TestCase):
    def setUp(self):
        self.config, self.images = load(ROOT / "deploy/config.example.json")

    def test_native_env_and_secret_mounts_survive_render_without_code_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copytree(ROOT / "deploy/k8s", root / "deploy/k8s")
            path = root / "deploy/k8s/base/api.yaml"
            base = list(yaml.safe_load_all(template_text("base/api.yaml", self.config, self.images, {})))
            api = next(o for o in base if o["kind"] == "Deployment")
            pod = api["spec"]["template"]["spec"]
            container = pod["containers"][0]
            # A new SDK variable needs no Python allowlist change. Values here
            # are fixtures, not assertions of mutable production defaults.
            container["env"].extend([
                {"name": "OTEL_TEST_FUTURE_OPTION", "value": "fixture"},
                {"name": "OTEL_EXPORTER_OTLP_HEADERS", "valueFrom": {"secretKeyRef": {"name": "otel-auth", "key": "headers"}}},
                {"name": "OTEL_EXPORTER_OTLP_CERTIFICATE", "value": "/otel-tls/ca.crt"},
            ])
            pod["volumes"].append({"name": "otel-tls", "secret": {"secretName": "otel-ca"}})
            container["volumeMounts"].append({"name": "otel-tls", "mountPath": "/otel-tls", "readOnly": True})
            path.write_text(yaml.safe_dump_all(base, sort_keys=False))
            expected = copy.deepcopy(container["env"])
            for entry in expected:
                if entry["name"] == "K8S_DEPLOYMENT_NAME":
                    entry["value"] = api["metadata"]["name"]
                elif entry["name"] == "K8S_CONTAINER_NAME":
                    entry["value"] = container["name"]
            with patch("ops.render.ROOT", root):
                objects = Project._yaml_objects(render(self.config, self.images, {}, root / "render"))
            actual = next(o for o in objects if o["kind"] == "Deployment" and o["metadata"]["name"] == "api")["spec"]["template"]["spec"]
            env = actual["containers"][0]["env"]
            names = [e["name"] for e in env]
            self.assertEqual(len(names), len(set(names)))
            # Preserve native declaration order (especially downward inputs before Resource).
            self.assertEqual([e for e in env if e["name"] in {x["name"] for x in expected}], expected)
            self.assertIn(pod["volumes"][-1], actual["volumes"])
            self.assertIn(container["volumeMounts"][-1], actual["containers"][0]["volumeMounts"])
            for obj in objects:
                if obj["kind"] == "Deployment" and obj["metadata"]["name"] != "api":
                    self.assertNotIn("OTEL_TEST_FUTURE_OPTION", json.dumps(obj))
                    self.assertNotIn("otel-auth", json.dumps(obj))
                    if obj["metadata"]["name"] in {"redis", "frontend"}:
                        self.assertNotIn("OTEL_", json.dumps(obj))

    def test_downward_inputs_precede_resource_and_use_real_pod_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            objects = Project._yaml_objects(render(self.config, self.images, {}, directory))
        for name in ("api", "worker-a", "worker-b"):
            workload = next(o for o in objects if o["kind"] == "Deployment" and o["metadata"]["name"] == name)
            with self.subTest(workload=name):
                self.assert_resource_names(workload)

    def test_resource_names_follow_final_kustomize_names(self):
        # Exercise actual Kustomize transformations, not just the source YAML.
        # A container rename patch must not require editing replacement selectors.
        for prefix, suffix, container_name in [
            ("review-", "", "api"),
            ("", "-v2", "api"),
            ("review-", "-v2", "api"),
            ("", "", "http-api"),
            ("review-", "-v2", "http-api"),
        ]:
            with self.subTest(prefix=prefix, suffix=suffix, container=container_name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                shutil.copytree(ROOT / "deploy/k8s", root / "deploy/k8s")
                kustomization = yaml.safe_load(template_text("kustomization.yaml", self.config, self.images, {}))
                kustomization.update(namePrefix=prefix, nameSuffix=suffix)
                kustomization.setdefault("patches", []).append({
                    "target": {"kind": "Deployment", "name": "api"},
                    "patch": json.dumps([{"op": "replace", "path": "/spec/template/spec/containers/0/name", "value": container_name}]),
                })
                (root / "deploy/k8s/kustomization.yaml").write_text(yaml.safe_dump(kustomization, sort_keys=False))
                with patch("ops.render.ROOT", root):
                    objects = Project._yaml_objects(render(self.config, self.images, {}, root / "render"))
                api = next(o for o in objects if o["kind"] == "Deployment" and
                           o["spec"]["selector"]["matchLabels"].get("app") == "t2i-api")
                self.assertEqual(api["metadata"]["name"], prefix + "api" + suffix)
                self.assertEqual(api["spec"]["template"]["spec"]["containers"][0]["name"], container_name)
                self.assert_resource_names(api)

    def assert_resource_names(self, api):
        app = api["spec"]["template"]["metadata"]["labels"]["app"]
        fields = {"metadata.namespace": "test-ns", "metadata.name": "api-pod", "metadata.uid": "pod-uid",
                  "spec.nodeName": "test-node", "metadata.labels['app']": app}
        container = api["spec"]["template"]["spec"]["containers"][0]
        env = {entry["name"]: entry for entry in container["env"]}
        for name, value in {"K8S_DEPLOYMENT_NAME": api["metadata"]["name"], "K8S_CONTAINER_NAME": container["name"]}.items():
            self.assertEqual(env[name], {"name": name, "value": value})
            self.assertIn("$(" + name + ")", env["OTEL_RESOURCE_ATTRIBUTES"]["value"])
        expanded = {}
        for entry in container["env"]:
            field = entry.get("valueFrom", {}).get("fieldRef", {}).get("fieldPath")
            if field is not None:
                self.assertIn(field, fields, "Only supported Pod Downward API inputs are allowed")
                expanded[entry["name"]] = fields[field]
            elif "value" in entry:
                value = entry["value"]
                for key, resolved in expanded.items():
                    value = value.replace("$(" + key + ")", resolved)
                expanded[entry["name"]] = value
        resource = expanded["OTEL_RESOURCE_ATTRIBUTES"]
        self.assertNotIn("$(", resource)
        attrs = dict(pair.split("=", 1) for pair in resource.split(","))
        self.assertEqual(attrs, {"deployment.environment.name": "prod", "service.version": "1.0.0",
                                "k8s.namespace.name": "test-ns", "k8s.pod.name": "api-pod", "k8s.pod.uid": "pod-uid",
                                "k8s.node.name": "test-node", "k8s.deployment.name": api["metadata"]["name"],
                                "k8s.container.name": container["name"],
                                "host": "test-node", "pod_name": "api-pod", "pod_namespace": "test-ns"})
        self.assertEqual(env["OTEL_SERVICE_NAME"]["valueFrom"]["fieldRef"]["fieldPath"], "metadata.labels['app']")
        self.assertEqual(expanded["OTEL_SERVICE_NAME"], app)
        if app == "t2i-api":
            self.assertEqual(expanded["OTEL_GO_X_RESOURCE"], "true")
        else:
            self.assertEqual(expanded["OTEL_METRIC_EXPORT_INTERVAL"], "10000")
        self.assertEqual(expanded["OTEL_EXPORTER_OTLP_PROTOCOL"], "http/protobuf")

    def test_old_json_configuration_requires_explicit_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            c = copy.deepcopy(self.config)
            c["otel"] = {"env": {"OTEL_SDK_DISABLED": "true"}}
            path.write_text(json.dumps(c))
            with self.assertRaisesRegex(ValueError, "configuration fields: otel"):
                load(path)

    def test_probe_manifest_change_does_not_invalidate_api_image(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "deploy/k8s/base").mkdir(parents=True)
            path = root / "deploy/k8s/base/api.yaml"
            path.write_text("before")
            with patch("ops.commands.ROOT", root):
                before = component_hash("api", self.config, self.images)
                path.write_text("after")
                self.assertEqual(component_hash("api", self.config, self.images), before)

    def test_capture_uses_live_configuration_and_resolves_control_references(self):
        container = {"name": "api", "env": [{"name": "OTEL_SDK_DISABLED", "value": "TRUE"}]}
        deployment = {"spec": {"template": {"spec": {"containers": [container]}}}}
        project = Mock()
        project.get.side_effect = lambda kind, name: deployment if kind == "deployment" else {"data": {"enabled": "false"}}
        self.assertFalse(trace_context_expected(project))
        container["env"] = [{"name": "OTEL_SDK_DISABLED", "valueFrom": {"configMapKeyRef": {"name": "controls", "key": "enabled"}}}]
        self.assertTrue(trace_context_expected(project))
        for key in ("OTEL_TRACES_EXPORTER", "OTEL_PROPAGATORS"):
            container["env"] = [{"name": key, "value": "none"}]
            self.assertFalse(trace_context_expected(project))
        container["env"] = [{"name": "OTEL_SDK_DISABLED", "value": "$(UNKNOWN)"}]
        with self.assertRaisesRegex(ValueError, "Cannot resolve"):
            trace_context_expected(project)
