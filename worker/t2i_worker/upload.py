"""Authenticated image storage client with bounded transient retries."""
import time
from urllib.parse import urlsplit
from opentelemetry.trace import SpanKind
import requests
from .observability import carrier, observe

IMAGE_ROUTE = "/internal/tasks/{id}/image"


class ImageClient:
    def __init__(self, settings, worker_id):
        self.settings, self.worker_id = settings, worker_id
        self.session = requests.Session()

    def save(self, task_id, data):
        origin = urlsplit(self.settings.api_url)
        url = self.settings.api_url + IMAGE_ROUTE.format(id=task_id)
        for attempt in range(3):
            try:
                data.seek(0)
                with observe("PUT " + IMAGE_ROUTE, kind=SpanKind.CLIENT, attributes={
                    "http.request.method": "PUT", "url.template": IMAGE_ROUTE,
                    "server.address": origin.hostname, "url.scheme": origin.scheme,
                    "server.port": origin.port or (443 if origin.scheme == "https" else 80),
                    "http.request.resend_count": attempt,
                }) as span:
                    with self.session.put(url, data=data, headers={"Authorization": "Bearer " + self.settings.token,
                         "X-Worker-ID": self.worker_id, "Content-Type": "image/png", **carrier()}, timeout=(5, 90)) as response:
                        span.set_attribute("http.response.status_code", response.status_code)
                        response.raise_for_status()
                return
            except requests.RequestException as error:
                if error.response is not None and error.response.status_code < 500 and error.response.status_code != 429:
                    raise
                if attempt == 2:
                    raise
                time.sleep(attempt + 1)

    def close(self):
        self.session.close()
