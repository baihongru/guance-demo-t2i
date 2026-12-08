"""Load business/deployment JSON; probe environment belongs to the API base manifest."""

import hashlib
from decimal import Decimal
import ipaddress
import json
import math
from pathlib import Path
import re
import sys
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
PROJECT = "guance-demo-t2i"
LABEL = "app.kubernetes.io/part-of"
COMPONENTS = ("api", "worker", "frontend", "profile")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def duration_seconds(value):
    if not re.fullmatch(r"(?:[0-9]+(?:\.[0-9]+)?(?:ms|s|m|h))+", value):
        raise ValueError("Invalid duration; use ms, s, m or h")
    units = {"ms": Decimal("0.001"), "s": 1, "m": 60, "h": 3600}
    return sum(
        Decimal(n) * units[u]
        for n, u in re.findall(r"([0-9]+(?:\.[0-9]+)?)(ms|s|m|h)", value)
    )


def acceptance_timeout(config):
    a = config["application"]
    return math.ceil(
        duration_seconds(a["queue_timeout"])
        + Decimal(a["execution_timeout_ms"]) / 1000
        + duration_seconds(a["cleanup_interval"])
        + config["acceptance"]["wait_margin_seconds"]
    )


class LoadedConfig(dict):
    pass


def load(path, action=None):
    path = Path(path).resolve()
    if not path.exists():
        raise ValueError(
            "Configuration does not exist: "
            + str(path)
            + "; run make init or use make render-example for an explicit example preview"
        )
    raw = path.read_bytes()
    config = LoadedConfig(json.loads(raw))
    config.source = str(path)
    config.source_sha256 = hashlib.sha256(raw).hexdigest()
    template = json.loads((ROOT / "deploy/config.example.json").read_text())

    # Commands use the same resolved structure, but validate only their inputs.
    # Defaults for unused sections are never deployed by these commands.
    scoped = {
        "sync": {"sync"},
        "build": {"build"}, "publish": {"build"},
        "worker-wheels": {"build"}, "update-worker-lock": {"build"},
        "dev-frontend": {"development", "rum"},
        "start": {"cluster", "replicas"}, "stop": {"cluster"}, "restart": {"cluster"},
        "inspect": {"cluster"}, "forward": {"cluster"},
        "credentials": {"cluster", "otel"}, "model-download": {"storage"},
    }
    if action in scoped:
        for section, defaults in template.items():
            if section not in scoped[action]:
                config[section] = defaults
    # Optional tool settings inherit defaults only for commands that use them.
    for section, actions in (("development", {"dev-frontend", "verify", "test-browser", "test-ui", "test-profile-browser", "test-rum-browser"}),
                             ("sync", {"sync"}), ("acceptance", {"verify", "test-browser", "test-profile-browser", "test-rum-browser"})):
        values = config.get(section, {}) if action is None or action in actions else {}
        if not isinstance(values, dict):
            raise ValueError("Expected object at " + section)
        config[section] = {**template[section], **values}
    if config["acceptance"]["base_url"] == "":
        config["acceptance"]["base_url"] = config["cluster"].get("public_origin", "") if isinstance(config.get("cluster"), dict) else ""
    if isinstance(config.get("otel"), dict):
        config["otel"].setdefault("worker_env", template["otel"]["worker_env"])

    def shape(value, expected, prefix=""):
        if type(value) is not type(expected):
            raise ValueError("Invalid configuration type: " + prefix)
        if isinstance(expected, dict) and prefix not in (
            "build.base_images",
            "otel.env", "otel.worker_env",
        ):
            if value.keys() != expected.keys():
                raise ValueError("Missing or unknown configuration fields: " + prefix)
            for key in expected:
                shape(value[key], expected[key], (prefix + "." + key).strip("."))

    shape(dict(config), template)
    replicas = config["replicas"]
    for service, count in replicas.items():
        limit = 1 if service in ("redis", "api", "profile") else 2**31 - 1
        if not 0 <= count <= limit:
            raise ValueError(f"replicas.{service} must be between 0 and {limit}")
    for service, dependency in (("api", "redis"), ("profile", "redis"), ("frontend", "api"),
                                ("worker-a", "api"), ("worker-b", "api")):
        if replicas[service] and not replicas[dependency]:
            raise ValueError(f"replicas.{service} requires replicas.{dependency} > 0")
    if not 1 <= config["application"]["worker_drain_seconds"] <= 86400:
        raise ValueError("application.worker_drain_seconds must be 1..86400")
    for name, value in [*config["otel"]["env"].items(), *config["otel"]["worker_env"].items()]:
        if (not re.fullmatch(r"OTEL_[A-Z0-9_]+", name) or not isinstance(value, str)
                or name.endswith("_HEADERS") or name in ("OTEL_SERVICE_NAME", "OTEL_RESOURCE_ATTRIBUTES")
                or "$(" in value or "\n" in value):
            raise ValueError("Invalid otel.env entry; use secrets.local.json for authentication")
        if name.endswith("_ENDPOINT") and value:
            u = urlparse(value)
            if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query or u.fragment:
                raise ValueError("Invalid otel.env endpoint; credentials belong in secrets.local.json")
    for name in ("environment", "version"):
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+", config["otel"][name]):
            raise ValueError("Invalid otel." + name)
    rum = config["rum"]
    for key in ("sessionSampleRate", "sessionReplaySampleRate"):
        if not 0 <= rum[key] <= 100:
            raise ValueError("RUM sampling must be between 0 and 100")
    if rum["traceType"] not in (
        "ddtrace", "zipkin", "zipkin_single_header", "w3c_traceparent",
        "w3c_traceparent_64bit", "skywalking_v3", "jaeger",
    ):
        raise ValueError("Unsupported RUM traceType")
    if rum["enabled"]:
        if any(not rum[k].strip() for k in ("applicationId", "clientToken", "site", "service", "env", "version")):
            raise ValueError("Enabled RUM requires explicit public client settings")
        u = urlparse(rum["site"])
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.path or u.query or u.fragment:
            raise ValueError("RUM site must be an HTTP(S) origin without credentials/path")
        if u.port is not None and not 1 <= u.port <= 65535:
            raise ValueError("Invalid RUM site port")
    c, b, a = config["cluster"], config["build"], config["application"]
    name = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
    for key in ("namespace", "application_secret"):
        if not re.fullmatch(name, c[key]) or len(c[key]) > 63:
            raise ValueError("Invalid " + key)
    if c["application_secret"] == "t2i-profile-access":
        raise ValueError("cluster.application_secret must differ from t2i-profile-access")
    for key in ("image_pull_secret", "storage_class"):
        if c[key] and not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", c[key]):
            raise ValueError("Invalid " + key)
    for origin in (
        c["public_origin"],
        c["profile_public_origin"],
        config["development"]["api_target"],
        config["acceptance"]["base_url"],
    ):
        u = urlparse(origin)
        if u.port is not None and not 1 <= u.port <= 65535:
            raise ValueError("Invalid origin port")
        if (
            u.scheme not in ("http", "https")
            or not u.hostname
            or u.username
            or u.password
            or u.path
            or u.query
            or u.fragment
        ):
            raise ValueError("Expected HTTP(S) origin without credentials/path")
    if (
        urlparse(c["public_origin"]).scheme == "https"
        and urlparse(config["acceptance"]["base_url"]).scheme != "https"
    ):
        raise ValueError(
            "HTTPS public_origin requires an HTTPS acceptance.base_url for Secure session cookies"
        )
    for key in ("node_port", "profile_node_port"):
        if c[key] != 0 and not 30000 <= c[key] <= 32767:
            raise ValueError("Invalid " + key)
    if c["profile_node_port"] and c["profile_node_port"] == c["node_port"]:
        raise ValueError("Profile and frontend NodePorts must differ")
    def origin_identity(value):
        url = urlparse(value)
        return url.scheme, url.hostname.encode("idna").decode("ascii"), url.port or (443 if url.scheme == "https" else 80)

    if origin_identity(c["profile_public_origin"]) == origin_identity(c["public_origin"]):
        raise ValueError("Profile requires its own public origin")
    if any(not isinstance(x, str) for x in c["trusted_proxy_cidrs"]):
        raise ValueError("Proxy CIDRs must be strings")
    for cidr in c["trusted_proxy_cidrs"]:
        ipaddress.ip_network(cidr)
    if any(not isinstance(x, str) for x in a["groups"]):
        raise ValueError("Execution groups must be strings")
    if (
        len(a["groups"]) != 2
        or len(set(a["groups"])) != 2
        or any(
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", g)
            for g in a["groups"]
        )
    ):
        raise ValueError("Deployment supports two distinct execution groups")
    for key in ("queue_timeout", "retention", "cleanup_interval"):
        try:
            seconds = duration_seconds(a[key])
        except ValueError:
            raise ValueError("Invalid application." + key + "; use ms, s, m or h") from None
        if not Decimal("0.001") <= seconds <= Decimal(2**63 - 1) / 10**9 or seconds * 1000 != (seconds * 1000).to_integral_value():
            raise ValueError("Invalid " + key)
    if config["acceptance"]["wait_margin_seconds"] < 1:
        raise ValueError("Acceptance wait margin must be positive")
    if (
        not a["username"]
        or a["max_active"] < 1
        or not 1 <= a["inference_steps"] <= 100
        or a["torch_threads"] < 1
        or a["lease_ms"] < 3000
        or a["execution_timeout_ms"] < 1000
    ):
        raise ValueError("Check application.username, max_active, inference_steps, torch_threads, lease_ms and execution_timeout_ms")
    if b["engine"] not in ("docker", "nerdctl") or b["platform"] != "linux/amd64":
        raise ValueError("Supported inference build: docker/nerdctl, linux/amd64")
    if b["registry"] and not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9.:/_-]*", b["registry"]
    ):
        raise ValueError("Invalid registry")
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", b["tag"]):
        raise ValueError("Invalid image tag")
    for key in ("goproxy", "pip_index"):
        if any(x in b[key] for x in ("\n", "\r", "@")):
            raise ValueError("Build endpoints cannot contain credentials")
    if not 1 <= config["development"]["frontend_port"] <= 65535:
        raise ValueError("Invalid development port")
    if (
        not config["development"]["frontend_host"]
        or not config["storage"]["model_source"]
    ):
        raise ValueError("Host and model source cannot be empty")

    def quantity(value):
        match = re.fullmatch(
            r"([0-9]+(?:\.[0-9]+)?)(m|Ki|Mi|Gi|Ti|Pi|Ei|k|M|G|T|P|E)?", value
        )
        if not match or Decimal(match[1]) <= 0:
            raise ValueError("Invalid positive resource quantity")
        suffix = match[2] or ""
        multiplier = {
            "": 1,
            "m": Decimal("0.001"),
            **{
                u: 1000 ** (i + 1) for i, u in enumerate(["k", "M", "G", "T", "P", "E"])
            },
            **{
                u: 1024 ** (i + 1)
                for i, u in enumerate(["Ki", "Mi", "Gi", "Ti", "Pi", "Ei"])
            },
        }[suffix]
        return Decimal(match[1]) * multiplier

    for key in ("artifacts", "profiles", "redis", "models"):
        quantity(config["storage"][key])
    for resources in config["resources"].values():
        for key in ("cpu", "memory"):
            if quantity(resources["requests"][key]) > quantity(
                resources["limits"][key]
            ):
                raise ValueError("Resource requests exceed limits")
    images = json.loads((ROOT / "deploy/images.lock.json").read_text())
    for key, value in b["base_images"].items():
        if key not in images:
            raise ValueError("Unknown base image " + key)
        images[key] = value
    for value in images.values():
        if not isinstance(value, str) or not re.fullmatch(
            r"[^\s@]+@sha256:[0-9a-f]{64}", value
        ):
            raise ValueError("Images must be digest pinned")
    print("Configuration: " + str(path), file=sys.stderr)
    return config, images


def public_rum_config(config):
    """Only the explicitly public RUM schema is served to browsers."""
    return dict(config["rum"]) if config["rum"]["enabled"] else {"enabled": False}
