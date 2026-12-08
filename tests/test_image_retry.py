"""Image failures: the remote shim retries when busy, and a failed job names the cause."""
import pytest
import requests

from app.services.media import imagegen
from app.services.media.imagegen import ImageGenError, RemoteBackend


class Resp:
    def __init__(self, code, content=b"png"):
        self.status_code, self.content = code, content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


def _backend(monkeypatch, seq):
    calls = []
    def post(url, **kw):
        calls.append(kw["timeout"])
        item = seq[min(len(calls) - 1, len(seq) - 1)]
        if isinstance(item, Exception):
            raise item
        return item
    monkeypatch.setattr(requests, "post", post)
    import app.services.media.safety as safety
    monkeypatch.setattr(safety, "validate_url", lambda u: None)
    return RemoteBackend("http://shim/api/image", "k", backoff=0, busy_poll=0), calls


def test_remote_retries_busy_then_succeeds(monkeypatch):
    b, calls = _backend(monkeypatch, [Resp(503), requests.ReadTimeout(), Resp(429), Resp(200, b"ok")])
    assert b.generate("x", 512, 512, 1) == b"ok" and len(calls) == 4


def test_429_is_wait_and_retry_not_failure(monkeypatch):
    b, calls = _backend(monkeypatch, [Resp(429)] * 30 + [Resp(200, b"ok")])
    b.BUSY_WAIT_S = 1000
    b.busy_poll = 0.0
    import time as _t
    monkeypatch.setattr(_t, "sleep", lambda s: None)
    assert b.generate("x", 512, 512, 1) == b"ok" and len(calls) == 31


def test_429_gives_up_only_after_busy_budget(monkeypatch):
    b, calls = _backend(monkeypatch, [Resp(429)])
    b.BUSY_WAIT_S, b.busy_poll = 30, 10
    import time as _t
    monkeypatch.setattr(_t, "sleep", lambda s: None)
    with pytest.raises(ImageGenError, match="still busy"):
        b.generate("x", 512, 512, 1)
    assert len(calls) == 4


def test_remote_gives_clear_error_after_retries(monkeypatch):
    b, calls = _backend(monkeypatch, [Resp(503)])
    with pytest.raises(ImageGenError, match="busy or not ready.*4 tries"):
        b.generate("x", 512, 512, 1)
    assert len(calls) == 4


def test_remote_auth_failure_is_not_retried(monkeypatch):
    b, calls = _backend(monkeypatch, [Resp(401)])
    with pytest.raises(ImageGenError, match="refused"):
        b.generate("x", 512, 512, 1)
    assert len(calls) == 1


def test_health_reports_down_server(monkeypatch, tmp_path, settings):
    from app.services.media.imagegen import ImageGenerator
    b = RemoteBackend("http://shim/api/image", "k")
    g = ImageGenerator(settings, None, backends=[b])
    def boom(*a, **k):
        raise requests.ConnectionError("x")
    monkeypatch.setattr(requests, "get", boom)
    assert "unreachable" in g.health()
    urls = []
    def get(u, **k):
        urls.append(u)
        return Resp(200 if u.endswith("/health") else 500)
    monkeypatch.setattr(requests, "get", get)
    assert g.health() == "" and urls == ["http://shim/health"]
    monkeypatch.setattr(requests, "get", lambda u, **k: Resp(404 if u.endswith("/health") else 404))
    assert g.health() == ""        # no /health route, root answers below 500
    monkeypatch.setattr(requests, "get", lambda u, **k: Resp(500))
    assert "500" in g.health()


def test_remote_500_names_server_and_status(monkeypatch):
    b, calls = _backend(monkeypatch, [Resp(500)])
    with pytest.raises(ImageGenError, match=r"remote image server shim answered HTTP 500"):
        b.generate("x", 512, 512, 1)


def test_remote_waits_long_enough_for_slow_cpu_shim(monkeypatch, settings):
    assert settings.image_api_timeout >= 360
    b, calls = _backend(monkeypatch, [Resp(200, b"ok")])
    assert b.timeout >= 360 and b.generate("x", 512, 512, 1) == b"ok"
    assert calls[0] == (10, b.timeout)


def test_model_request_waits_on_429_and_falls_back_on_400(monkeypatch):
    import time as _t
    monkeypatch.setattr(_t, "sleep", lambda s: None)
    sent = []
    seq = [Resp(429), Resp(429), Resp(400), Resp(200, b"plain")]
    def post(url, **kw):
        sent.append(kw["json"].get("model"))
        return seq[len(sent) - 1]
    monkeypatch.setattr(requests, "post", post)
    import app.services.media.safety as safety
    monkeypatch.setattr(safety, "validate_url", lambda u: None)
    b = RemoteBackend("http://shim/api/image", "k", model="hyper-sd15-2step", backoff=0, busy_poll=0)
    assert b.generate("x", 512, 512, 1) == b"plain"
    assert sent == ["hyper-sd15-2step"] * 3 + [None] and b.model == "stabilityai/sd-turbo"
