"""Native deployment declarations and operation templates preserve runtime contracts."""
import copy
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from jinja2 import UndefinedError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from ops.config import ROOT, load
from ops.commands import Project
from ops.render import render, operation


class DeploymentTemplateTests(unittest.TestCase):
    def setUp(self):
        self.config, self.images = load(ROOT / "deploy/config.example.json")

    def test_optional_fields_and_untrusted_scalar_values(self):
        c = copy.deepcopy(self.config)
        c['cluster'].update(node_port=0, profile_node_port=0, image_pull_secret='', storage_class='')
        c['application']['username'] = 'quoted "name"\n---\nkind: Secret\nvalue=$(VALUE)'
        with tempfile.TemporaryDirectory() as directory:
            objects = Project._yaml_objects(render(c, self.images, {}, directory))
        self.assertFalse(any(o['kind'] == 'Secret' for o in objects))
        cm = next(o for o in objects if o['kind']=='ConfigMap' and 'APP_USERNAME' in o['data'])
        self.assertEqual(cm['data']['APP_USERNAME'], c['application']['username'])
        for obj in objects:
            if obj['kind'] == 'PersistentVolumeClaim':
                self.assertNotIn('storageClassName', obj['spec'])  # empty is not equivalent to omitted
            if obj['kind'] == 'Deployment':
                self.assertNotIn('imagePullSecrets', obj['spec']['template']['spec'])
            if obj['kind'] == 'Service':
                self.assertNotEqual(obj['spec'].get('type'), 'NodePort')
                self.assertNotIn('externalTrafficPolicy', obj['spec'])
                self.assertTrue(all('nodePort' not in p for p in obj['spec']['ports']))
        c['cluster'].update(node_port=31002, image_pull_secret='registry-auth', storage_class='provided-class')
        with tempfile.TemporaryDirectory() as directory:
            objects = Project._yaml_objects(render(c, self.images, {}, directory))
        for obj in objects:
            if obj['kind'] == 'PersistentVolumeClaim':
                self.assertEqual(obj['spec']['storageClassName'], 'provided-class')
            if obj['kind'] == 'Deployment':
                self.assertEqual(obj['spec']['template']['spec']['imagePullSecrets'], [{'name':'registry-auth'}])

    def test_missing_template_input_fails_before_kustomize(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copytree(ROOT/'deploy/k8s', root/'deploy/k8s')
            p = root/'deploy/k8s/base/api.yaml'
            p.write_text(p.read_text()+'\n# {{ config.missing_required_value }}\n')
            with patch('ops.render.ROOT', root), patch('ops.render.subprocess.check_output') as command:
                with self.assertRaises(UndefinedError):
                    render(self.config, self.images, {}, root/'output')
                command.assert_not_called()

    def test_operation_templates_preserve_permissions_identity_and_escaping(self):
        c = self.config
        c['cluster']['image_pull_secret'] = 'registry-auth'
        release = {'worker': {'digest': 'registry/worker@sha256:'+'a'*64}}
        for copy_model in [False, True]:
            obj = operation('model-check', c, self.images, release, name='model-check-test', copy=copy_model)
            spec = obj['spec']; container = spec['containers'][0]
            self.assertEqual(obj['metadata']['name'], 'model-check-test')
            self.assertEqual(container['image'], release['worker']['digest'])
            self.assertEqual(container['resources'], c['resources']['model_check'])
            self.assertEqual(container['volumeMounts'][0]['readOnly'], not copy_model)
            self.assertEqual('fsGroup' in spec['securityContext'], copy_model)
            self.assertFalse(spec['automountServiceAccountToken'])
            self.assertTrue(container['securityContext']['readOnlyRootFilesystem'])
            self.assertEqual(spec['imagePullSecrets'], [{'name':'registry-auth'}])
        credentials = {'APP_PASSWORD':'fixture "quote"\n---\nvalue', 'WORKER_TOKEN':'fixture: token'}
        secret = operation('secret', c, self.images, {}, credentials=credentials)
        self.assertEqual(secret['stringData'], credentials)
        self.assertEqual(secret['metadata']['name'], c['cluster']['application_secret'])
        namespace = operation('namespace', c, self.images, {})
        self.assertEqual(namespace['metadata']['name'], c['cluster']['namespace'])
        stamp = operation('secret-version', c, self.images, {}, secret_version='uid:8')
        self.assertEqual(stamp['spec']['template']['metadata']['annotations']['t2i.guance-demo/secret-version'], 'uid:8')
