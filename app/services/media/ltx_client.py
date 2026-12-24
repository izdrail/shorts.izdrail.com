"""Server-side client for the private LTX service. Browser input cannot select an upstream URL."""
from __future__ import annotations

import re
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx


class VideoBackendError(RuntimeError):
    def __init__(self, code: int, detail: str):
        super().__init__(detail)
        self.code = code


class VideoAdmissionClosed(VideoBackendError):
    """Explicit job-admission response from the private worker."""
    def __init__(self):
        super().__init__(503, "Local video generation is paused.")


MAX_CLIP_BYTES = 50 * 1024**2
JOB_ID = re.compile(r"[0-9a-f]{32}").fullmatch
RANGE = re.compile(r"bytes=(?:[0-9]{1,10}-[0-9]{0,10}|-[0-9]{1,10})").fullmatch


class LocalVideoClient:
    def __init__(self, url: str, token: str, transport=None, *, socket: str = ""):
        u = urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query or u.fragment:
            raise ValueError("set a private HTTP(S) video generation service URL")
        if len(token) < 32:
            raise ValueError("VIDEO_GENERATION_TOKEN requires at least 32 characters")
        self.url, self.token, self.transport, self.socket = url.rstrip("/"), token, transport, socket

    @classmethod
    def from_settings(cls, settings):
        url = settings.video_generation_url
        if not url:
            return None
        socket = settings.video_generation_socket
        if socket and (not Path(socket).is_absolute() or url.rstrip("/") != "http://ltx.internal"):
            raise ValueError("The local LTX socket needs http://ltx.internal and an absolute path")
        return cls(url, settings.video_generation_token, socket=socket) if socket else cls(url, settings.video_generation_token)

    def _client(self):
        transport = self.transport
        if self.socket:
            transport = httpx.HTTPTransport(uds=self.socket, retries=0, trust_env=False)
        return httpx.Client(base_url=self.url + "/", headers={"Authorization": "Bearer " + self.token},
                            timeout=httpx.Timeout(10, connect=4), follow_redirects=False, trust_env=False, transport=transport)

    @staticmethod
    def _job(jid: str):
        if not JOB_ID(jid):
            raise VideoBackendError(404, "Unknown generation job")
        return f"jobs/{jid}"

    @staticmethod
    def _check(response, *, admission_response: bool = False):
        if admission_response and response.status_code == 503:
            try:
                data = response.json()
            except (ValueError, UnicodeError):
                data = None
            if isinstance(data, dict) and data.get("detail") == "LTX job admission is closed":
                raise VideoAdmissionClosed()
        if response.status_code not in {200, 202, 206}:
            msg = {404: "Unknown generation job", 409: "The video is not ready yet", 410: "The generated file is no longer available",
                   422: "Those settings are not available in the enabled profile", 429: "The video queue is full",
                   503: "The local video engine is not ready", 416: "Invalid video byte range"}
            code = response.status_code if response.status_code in msg else 502
            raise VideoBackendError(code, msg.get(code, "The local video engine returned an unexpected response"))

    def _json(self, method, path, **kw):
        try:
            with self._client() as c:
                req = c.request(method, path, **kw)
                self._check(req, admission_response=method == "POST" and path == "jobs")
                result = req.json()
                if not isinstance(result, dict):
                    raise ValueError("Invalid engine response")
                return result
        except (httpx.HTTPError, ValueError) as exc:
            raise VideoBackendError(502, "The local video engine could not be reached") from exc

    def health(self): return self._json("GET", "health")
    def capabilities(self): return self._json("GET", "capabilities")
    def models(self): return self._json("GET", "models")
    def queue(self, limit=20): return self._json("GET", "jobs", params={"limit": limit})
    def telemetry(self): return self._json("GET", "telemetry")
    def retry(self, jid, key): return self._json("POST", self._job(jid) + "/retry", headers={"Idempotency-Key": key})
    def start(self, data, key): return self._json("POST", "jobs", json=data, headers={"Idempotency-Key": key})
    def status(self, jid): return self._json("GET", self._job(jid))
    def cancel(self, jid): return self._json("POST", self._job(jid) + "/cancel")

    @contextmanager
    def stream(self, jid, byte_range=""):
        if byte_range and not RANGE(byte_range):
            raise VideoBackendError(416, "Invalid video byte range")
        with self._stream_file(jid, "result", "video/mp4", MAX_CLIP_BYTES, byte_range) as response:
            yield response

    def poster(self, jid):
        return self._stream_file(jid, "poster", "image/jpeg", 262144)

    @contextmanager
    def _stream_file(self, jid, suffix, mime, max_bytes, byte_range=""):
        try:
            with self._client() as client:
                with client.stream("GET", self._job(jid) + "/" + suffix, headers={"Range": byte_range} if byte_range else {}) as r:
                    self._check(r)
                    if r.headers.get("Content-Type", "").split(";", 1)[0] != mime:
                        raise VideoBackendError(502, "The engine did not return the requested media type")
                    size = r.headers.get("Content-Length")
                    if size is None or not size.isdecimal() or not 0 < int(size) <= max_bytes:
                        raise VideoBackendError(502, "The generated video has an invalid size")
                    yield r
        except httpx.HTTPError as exc:
            raise VideoBackendError(502, "The local video engine could not deliver the clip") from exc

    def fetch(self, jid: str, target: Path):
        with self.stream(jid) as r, target.open("xb") as f:
            size = 0
            for chunk in r.iter_raw():
                size += len(chunk)
                if size > MAX_CLIP_BYTES:
                    raise VideoBackendError(502, "Generated video exceeded the size limit")
                f.write(chunk)
            if size != int(r.headers["Content-Length"]):
                raise VideoBackendError(502, "The generated clip did not finish downloading")
