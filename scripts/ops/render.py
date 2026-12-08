"""Execute versioned deployment templates; no Kubernetes declarations live here."""

from pathlib import Path
import re
import sys
import shutil
import subprocess

from .config import ROOT, public_rum_config


def template_text(template, config, images, releases, **values):
    from jinja2 import Environment, FileSystemLoader, StrictUndefined

    environment = Environment(
        loader=FileSystemLoader(ROOT / "deploy/k8s"),
        undefined=StrictUndefined,
        autoescape=False,
        keep_trailing_newline=True,
    )
    environment.policies["json.dumps_kwargs"] = {"sort_keys": False}
    return environment.get_template(template).render(
        config=config, images=images, releases=releases,
        public_rum=public_rum_config(config), **values,
    )


def operation(template, config, images, releases, **values):
    import yaml

    # Secret creation renders in memory and is sent on stdin, never to a run file.
    return yaml.safe_load(template_text("operations/" + template + ".yaml", config, images, releases, **values))


def validate_manifest(objects, config):
    maps = {o["metadata"]["name"]: o.get("data", {}) for o in objects if o["kind"] == "ConfigMap"}
    found = set()
    for obj in objects:
        if obj["kind"] != "Deployment":
            continue
        name = obj["metadata"]["name"]
        spec = obj["spec"]
        labels = spec["selector"]["matchLabels"]
        role = labels["app"].removeprefix("t2i-")
        slot = "worker-" + labels["group"][-1] if role == "worker" else role
        if slot not in config["replicas"] or slot in found:
            raise ValueError(f"Unexpected or duplicate Deployment/{name}; check deploy/k8s/base")
        found.add(slot)
        if type(spec.get("replicas")) is not int or spec["replicas"] != config["replicas"][slot]:
            raise ValueError(f"Deployment/{name} replicas disagrees with deploy/config.local.json replicas.{slot}")
        for container in spec["template"]["spec"]["containers"]:
            where = f"Deployment/{name} container {container['name']} (deploy/k8s or deploy/config.local.json)"
            known, external = set(), []
            for source in container.get("envFrom", []):
                prefix = source.get("prefix", "")
                ref = source.get("configMapRef", {}).get("name")
                if ref in maps:
                    known.update(prefix + k for k in maps[ref])
                else:
                    external.append(prefix)
            entries = container.get("env", [])
            names = [entry["name"] for entry in entries]
            if len(names) != len(set(names)):
                raise ValueError(where + ": duplicate env name")
            for entry in entries:
                key = entry["name"]
                value = entry.get("value", "")
                for match in re.finditer(r"\$\$|\$\(([^)]+)\)", value):
                    ref = match.group(1)
                    if ref is None or ref in known:
                        continue
                    if any(ref.startswith(prefix) for prefix in external):
                        print(f"{where}: external envFrom may supply {ref} for {key}", file=sys.stderr)
                    elif ref in names:
                        raise ValueError(f"{where}: {key} references {ref} before declaration")
                    else:
                        raise ValueError(f"{where}: {key} references missing {ref}")
                if key in ("K8S_DEPLOYMENT_NAME", "K8S_CONTAINER_NAME") and value != (
                    name if key == "K8S_DEPLOYMENT_NAME" else container["name"]
                ):
                    raise ValueError(f"{where}: invalid replacement for {key}")
                known.add(key)
    if found != config["replicas"].keys():
        raise ValueError("Missing deployments in deploy/k8s: " + ", ".join(sorted(config["replicas"].keys() - found)))


def render(config, images, releases, destination):
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    if (destination / "base").exists():
        shutil.rmtree(destination / "base")
    source = ROOT / "deploy/k8s"
    for path in [source / "kustomization.yaml", *sorted((source / "base").rglob("*"))]:
        if not path.is_file():
            continue
        relative = path.relative_to(source)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(template_text(str(relative), config, images, releases))
    rendered = subprocess.check_output(
        ["kubectl", "kustomize", str(destination)], cwd=ROOT, text=True
    )
    import yaml
    validate_manifest(list(yaml.safe_load_all(rendered)), config)
    (destination / "deployment.yaml").write_text(rendered)
    return destination / "deployment.yaml"
