"""Run inside each worker after deployment; input is private JSON on stdin.

Checks worker environment and real API authentication without creating tasks.
Never emit credentials, response bodies or session cookies.
"""

import http.cookiejar
import json
import os
import sys
import urllib.error
import urllib.request


def check(credentials):
    if os.environ.get("WORKER_TOKEN") != credentials["WORKER_TOKEN"]:
        raise RuntimeError("Worker credential has not been refreshed")
    base = os.environ["API_URL"].rstrip("/")
    jar = http.cookiejar.CookieJar()
    client = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def request(path, body, expected, headers=None):
        req = urllib.request.Request(
            base + path,
            data=body,
            headers=headers or {},
            method="PUT" if path.startswith("/internal/") else "POST",
        )
        try:
            response = client.open(req, timeout=10)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            if response.status != expected:
                raise RuntimeError("Credential verification returned unexpected status")
            response.read()

    try:
        request(
            "/api/login",
            json.dumps(
                {
                    "username": credentials["APP_USERNAME"],
                    "password": credentials["APP_PASSWORD"],
                }
            ).encode(),
            200,
            {"Content-Type": "application/json"},
        )
        # Invalid task identity stops before storage access, after token validation.
        request("/internal/tasks/credential-check/image", b"", 401)
        request(
            "/internal/tasks/credential-check/image",
            b"",
            400,
            {"Authorization": "Bearer " + os.environ["WORKER_TOKEN"]},
        )
    finally:
        if list(jar):
            request(
                "/api/logout",
                b"",
                204,
                {"Cookie": "; ".join(c.name + "=" + c.value for c in jar)},
            )


if __name__ == "__main__":
    try:
        check(json.load(sys.stdin))
    except Exception:
        sys.exit(
            "Credential verification failed; check API availability and Secret rollout"
        )
