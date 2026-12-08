"""Read-only capture of a just-published envelope, used by deployed browser tests."""
import base64
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from ops.config import digest, load
from ops.commands import Project


def trace_context_expected(project):
    """Read the deployed API's capture controls, never the local desired config.

    Read only referenced control keys; OTLP authentication headers are irrelevant.
    Unresolvable controls fail verification instead of silently skipping capture.
    """
    deployed = project.get("deployment", "api")
    container = next(c for c in deployed["spec"]["template"]["spec"]["containers"] if c["name"] == "api")
    defaults = {"OTEL_SDK_DISABLED": "false", "OTEL_TRACES_EXPORTER": "otlp", "OTEL_PROPAGATORS": "tracecontext"}
    entries = {e["name"]: e for e in container.get("env", [])}
    controls = {}
    for key, default in defaults.items():
        entry = entries.get(key)
        value = default
        if entry is None:
            for source in container.get("envFrom", []):
                prefix = source.get("prefix", "")
                if not key.startswith(prefix):
                    continue
                kind = "secret" if "secretRef" in source else "configmap"
                ref = source.get("secretRef", source.get("configMapRef"))
                obj = project.get(kind, ref["name"])
                if not obj and not ref.get("optional"):
                    raise ValueError("Missing deployed telemetry control source")
                raw = (obj or {}).get("data", {}).get(key[len(prefix):])
                if raw is not None:
                    value = base64.b64decode(raw).decode() if kind == "secret" else raw
        elif "value" in entry:
            value = entry["value"]
        else:
            source = entry.get("valueFrom", {})
            kind = "secret" if "secretKeyRef" in source else "configmap"
            ref = source.get("secretKeyRef", source.get("configMapKeyRef"))
            if not ref:
                raise ValueError("Cannot resolve deployed telemetry capture control")
            obj = project.get(kind, ref["name"])
            raw = (obj or {}).get("data", {}).get(ref["key"])
            if raw is None and not ref.get("optional"):
                raise ValueError("Missing deployed telemetry capture control")
            if raw is not None:
                value = base64.b64decode(raw).decode() if kind == "secret" else raw
        if "$(" in value:
            raise ValueError("Cannot resolve expanded telemetry capture control")
        controls[key] = value or default
    return (controls["OTEL_SDK_DISABLED"].lower() != "true"
            and controls["OTEL_TRACES_EXPORTER"] != "none"
            and controls["OTEL_PROPAGATORS"] != "none")


def capture(task):
    spec = json.loads(os.environ["T2I_TARGET_BINDING"])
    config, images = load(spec["config_path"])
    if config.source_sha256 != spec["config_sha256"] or digest(config) != spec["effective_sha256"]:
        raise ValueError("Acceptance configuration changed before envelope capture")
    project = Project(config, images)
    if not trace_context_expected(project):
        return {"task_id": task["task_id"], "capture": "disabled_by_deployed_configuration"}
    ident, group = task["task_id"], task["group_id"]
    if not re.fullmatch(r"[0-9a-f]{32}", ident) or group not in config["application"]["groups"]:
        raise ValueError("Invalid published task identity")
    script = """
if redis.call('HGET',KEYS[1],'owner') ~= ARGV[1] then return false end
local id=redis.call('HGET',KEYS[1],'message_id')
if not id then return false end
return cjson.encode(redis.call('XRANGE',KEYS[2],id,id))
"""
    output = project.kubectl("exec", "deployment/redis", "--", "redis-cli", "--raw", "EVAL", script, "2", "task:"+ident, "queue:tasks:"+group, config["application"]["username"], capture_output=True, text=True, timeout=15).stdout
    rows = json.loads(output)
    if len(rows) != 1:
        raise ValueError("Published envelope already removed or missing; cannot verify injection")
    fields = dict(zip(rows[0][1][::2], rows[0][1][1::2]))
    if fields.get("task_id") != ident:
        raise ValueError("Envelope task identity mismatch")
    context = json.loads(fields["otel_context"])
    if not re.fullmatch(r"00-[0-9a-f]{32}-[0-9a-f]{16}-0[01]", context.get("traceparent", "")) or set(context) - {"traceparent", "tracestate"}:
        raise ValueError("Missing or unsafe W3C context")
    return {"task_id": ident, "message_id": rows[0][0], "context": context}


if __name__ == "__main__":
    print(json.dumps(capture(json.load(sys.stdin))))
