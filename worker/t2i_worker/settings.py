"""Validated process configuration."""
from dataclasses import dataclass
import os
import re
from pathlib import Path
from urllib.parse import urlparse


def valid_group(value):
    return re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", value) is not None


@dataclass(frozen=True)
class Settings:
    redis_url: str
    api_url: str
    token: str
    group: str
    model_path: Path
    ready_file: Path
    steps: int = 12
    threads: int = 2
    lease_ms: int = 180_000
    execution_timeout_ms: int = 900_000
    profile_url: str = ""
    profile_directory: str = ""
    drain_seconds: int = 120

    @classmethod
    def load(cls):
        group = os.environ.get("GROUP_ID", "group-a")
        if not valid_group(group):
            raise ValueError("invalid GROUP_ID")
        api = os.environ.get("API_URL", "http://localhost:8080").rstrip("/")
        parsed = urlparse(api)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise ValueError("API_URL must be an HTTP(S) origin")
        token = os.environ.get("WORKER_TOKEN", "")
        if not token:
            raise ValueError("WORKER_TOKEN is required")
        def integer(name, default, minimum, maximum=None):
            raw = os.environ.get(name, str(default))
            if not re.fullmatch("[0-9]+", raw):
                raise ValueError(name + " requires an integer")
            value = int(raw)
            if value < minimum or maximum is not None and value > maximum:
                raise ValueError(name + " outside supported range")
            return value

        steps = integer("INFERENCE_STEPS", 12, 1, 100)
        threads = integer("TORCH_THREADS", 2, 1)
        lease_ms = integer("LEASE_MS", 180000, 3000)
        timeout_ms = integer("EXECUTION_TIMEOUT_MS", 900000, 1000)
        drain = integer("WORKER_DRAIN_SECONDS", 120, 1, 86400)
        from .profiling import profile_origin
        value = os.environ.get("PROFILE_URL", "")
        profile_url = profile_origin(value)
        if value and not profile_url:
            import logging
            logging.getLogger(__name__).warning("Profile disabled: invalid PROFILE_URL")
        return cls(os.environ.get("REDIS_URL", "redis://localhost:6379/0"), api, token, group,
                   Path(os.environ.get("MODEL_PATH", "./models/tiny-sd")),
                   Path(os.environ.get("READY_FILE", "/tmp/t2i-ready")), steps, threads, lease_ms, timeout_ms,
                   profile_url, os.environ.get("PROFILE_TMP_DIR", ""), drain)
