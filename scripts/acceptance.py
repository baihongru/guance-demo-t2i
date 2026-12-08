"""Exercise the deployed business flow; credentials never appear in output."""

import argparse
import http.cookiejar
import json
import os
import re
import struct
import time
import urllib.error
import urllib.request
import zlib
from pathlib import Path


def require(condition, message):
    if not condition:
        raise ValueError(message)


def png_check(data):
    require(
        isinstance(data, bytes) and 8 <= len(data) <= 8 * 1024 * 1024,
        "Invalid PNG size",
    )
    require(data[:8] == b"\x89PNG\r\n\x1a\n", "Invalid PNG signature")
    offset, compressed, dimensions, ended = 8, b"", None, False
    while offset < len(data):
        require(offset + 12 <= len(data), "Truncated PNG chunk")
        length = struct.unpack(">I", data[offset : offset + 4])[0]
        require(offset + length + 12 <= len(data), "Truncated PNG payload")
        kind = data[offset + 4 : offset + 8]
        payload = data[offset + 8 : offset + 8 + length]
        crc = struct.unpack(">I", data[offset + 8 + length : offset + 12 + length])[0]
        require(zlib.crc32(kind + payload) & 0xFFFFFFFF == crc, "PNG CRC mismatch")
        require(dimensions is not None or kind == b"IHDR", "PNG must start with IHDR")
        if kind == b"IHDR":
            require(dimensions is None and length == 13, "Invalid PNG IHDR")
            dimensions = struct.unpack(">IIBBBBB", payload)
            require(dimensions[:2] == (256, 256), "Unexpected PNG dimensions")
            require(
                dimensions[2] == 8
                and dimensions[3] in (2, 6)
                and dimensions[4:] == (0, 0, 0),
                "Expected non-interlaced 8-bit RGB/RGBA model output",
            )
        elif kind == b"IDAT":
            compressed += payload
        elif kind == b"IEND":
            require(length == 0 and offset + 12 == len(data), "Invalid PNG ending")
            ended = True
        elif kind != b"PLTE" and not (kind[0] & 32):
            raise ValueError("Unsupported critical PNG chunk")
        offset += 12 + length
    require(ended and dimensions is not None and compressed, "Incomplete PNG")
    stride = 1 + 256 * (3 if dimensions[3] == 2 else 4)
    decoder = zlib.decompressobj()
    raw = decoder.decompress(compressed, stride * 256 + 1)
    require(
        decoder.eof and not decoder.unused_data and not decoder.unconsumed_tail,
        "Invalid PNG compressed stream",
    )
    require(
        len(raw) == stride * 256
        and all(raw[i] <= 4 for i in range(0, len(raw), stride)),
        "Invalid PNG scanlines",
    )
    return {"width": 256, "height": 256, "bytes": len(data)}


class Client:
    def __init__(self, base, origin=None):
        self.base, self.origin = base.rstrip("/"), origin or base.rstrip("/")
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )

    def request(self, path, method="GET", body=None, expected=200):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path,
            data,
            method=method,
            headers={"Content-Type": "application/json", "Origin": self.origin},
        )
        try:
            response = self.opener.open(req, timeout=20)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            raw = response.read()
            require(
                response.status == expected,
                f"Unexpected HTTP status for {path}: {response.status}; expected {expected}",
            )
            if "image/png" in response.headers.get("Content-Type", ""):
                return raw
            return json.loads(raw) if raw else None


class TaskFailed(RuntimeError):
    pass


class AcceptanceTimeout(TimeoutError):
    pass


def wait_for_task(client, task_id, timeout):
    deadline = time.monotonic() + timeout
    while True:
        task = client.request("/api/tasks/" + task_id)
        require(task.get("task_id") == task_id, "Task response identity mismatch")
        if task["status"] == "failed":
            raise TaskFailed(
                "Task failed: " + task_id + ": " + task.get("error", "unknown")
            )
        if task["status"] == "succeeded":
            return task
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AcceptanceTimeout(
                "Acceptance wait expired; task may still be active: " + task_id
            )
        time.sleep(min(1, remaining))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--base", default="http://127.0.0.1:30088")
    p.add_argument("--origin", default="http://localhost:18088")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--task-timeout-seconds", type=int, required=True)
    args = p.parse_args()
    if args.task_timeout_seconds <= 0:
        p.error("Task timeout must be positive")
    username = os.environ.get("APP_USERNAME")
    password = os.environ.pop("APP_PASSWORD", None)
    if not username or not password:
        p.error("APP_USERNAME and APP_PASSWORD must be non-empty environment variables")
    if not os.environ.get("T2I_TARGET_BINDING"):
        p.error("Run acceptance through make verify with an explicit target binding")
    client = Client(args.base, args.origin)
    client.request("/api/me", expected=401)
    client.request("/api/login", "POST", {"username": username, "password": password})
    require(
        client.request("/api/me")["username"] == username, "Session username mismatch"
    )
    cookies = list(client.jar)
    require(
        len(cookies) == 1 and cookies[0].has_nonstandard_attr("HttpOnly"),
        "Missing HttpOnly session cookie",
    )
    task = client.request(
        "/api/tasks",
        "POST",
        {"prompt": "A small red house in a green meadow, watercolor painting"},
        202,
    )
    task_id = task["task_id"]
    require(
        isinstance(task_id, str) and re.fullmatch(r"[0-9a-f]{32}", task_id),
        "Invalid submitted task ID",
    )
    submitted = task
    checks = {
        "task_id": task_id,
        "login_session": True,
        "file_cleanup_verified": False,
        "passed": False,
        "phase": "task-wait",
        "task_timeout_seconds": args.task_timeout_seconds,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(checks, indent=2) + "\n")
    try:
        task = wait_for_task(client, task_id, args.task_timeout_seconds)
        checks["phase"] = "http-results"
        require(
            all(
                task[k] == submitted[k]
                for k in ("task_id", "prompt", "created_ms", "group_id")
            ),
            "Submitted task identity changed",
        )
        require(
            task["image_url"] == "/api/tasks/" + task_id + "/image",
            "Image belongs to a different task",
        )
        image = client.request(task["image_url"])
        checks["png"] = png_check(image)
        checks["duration_seconds"] = task["duration_seconds"]
        checks["group"] = task["group_id"]
        require(
            any(x["task_id"] == task_id for x in client.request("/api/tasks")),
            "Task missing from history",
        )
        checks["history"] = True
        checks["phase"] = "target-binding"
        from task_binding import bind_target

        checks["target_binding"] = bind_target(submitted)
        # No deletion is permitted until the task has been observed in the configured cluster.
        client.request("/api/tasks/" + task_id, "DELETE", expected=202)
        client.request("/api/tasks/" + task_id, expected=404)
        client.request("/api/tasks/" + task_id + "/image", expected=404)
        checks["delete_hidden"] = True
        client.request("/api/logout", "POST", expected=204)
        client.request("/api/me", expected=401)
        checks["logout"] = True
        checks["phase"] = "http-complete"
        print(json.dumps(checks))
    except Exception as error:
        checks["phase"] = (
            "task-failed"
            if isinstance(error, TaskFailed)
            else (
                "acceptance-timeout"
                if isinstance(error, AcceptanceTimeout)
                else "error"
            )
        )
        checks["error"] = str(error)
        raise
    finally:
        # Waiting timeout does not cancel a possibly healthy task; retain its identity.
        args.output.write_text(json.dumps(checks, indent=2) + "\n")


if __name__ == "__main__":
    main()
