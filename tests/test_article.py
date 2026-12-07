import pytest

from app.services.media import article
from app.services.media.article import find_link, parse_page, read_article
from app.services.media.safety import UnsafeInput

NEWS = """<html><head><title>Fallback</title>
<meta property="og:title" content="Council approves new bridge">
<meta property="og:description" content="The vote passed 7 to 2.">
<meta property="og:image" content="/img/hero.jpg">
<meta property="og:site_name" content="Daily Example"></head>
<body><nav><p>menu menu menu menu menu menu menu menu menu menu menu menu menu menu menu menu</p></nav>
<h1>Council approves new bridge</h1>
<img src="/img/logo.png"><img src="/img/photo2.jpg" width="800" height="500"><img src="/t.jpg" width="20" height="20">
<p>The city council voted on Tuesday night to approve a new river bridge after two years of debate and public hearings.</p>
<p>short</p></body></html>"""

PRODUCT = """<html><head><title>Mug</title>
<script type="application/ld+json">{"@type":"Product","name":"Blue Mug","description":"A sturdy mug.","image":["https://cdn.example.com/mug1.jpg","https://cdn.example.com/mug2.jpg"]}</script>
</head><body></body></html>"""


def test_parse_news_page():
    a = parse_page(NEWS, "https://news.example.com/a/1")
    assert a.title == "Council approves new bridge" and a.site == "Daily Example" and a.kind == "article"
    assert a.images[0] == "https://news.example.com/img/hero.jpg"
    assert "https://news.example.com/img/photo2.jpg" in a.images
    assert not any("logo" in i or "t.jpg" in i for i in a.images)
    assert "voted on Tuesday" in a.text and "menu" not in a.text and "short" not in a.text


def test_parse_product_page_uses_jsonld():
    a = parse_page(PRODUCT, "https://shop.example.com/p/1")
    assert a.kind == "product" and a.title == "Blue Mug" and a.images == ["https://cdn.example.com/mug1.jpg", "https://cdn.example.com/mug2.jpg"]


def test_find_link_skips_youtube_and_trailing_punctuation():
    assert find_link("make a short from https://news.example.com/a/1.") == "https://news.example.com/a/1"
    assert find_link("music https://youtu.be/abc123") is None
    assert find_link("no link here") is None


class _Resp:
    def __init__(self, status=200, headers=None, body=b""):
        self.status_code, self.headers, self.body, self.encoding = status, headers or {}, body, "utf-8"
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def raise_for_status(self): pass
    def iter_content(self, n): yield self.body


class _Session:
    def __init__(self, resps): self.resps, self.urls = list(resps), []
    def get(self, url, **kw):
        self.urls.append(url)
        return self.resps.pop(0)


def test_read_article_follows_redirect_and_upgrades_http(monkeypatch):
    monkeypatch.setattr(article, "validate_url", lambda u: u)
    s = _Session([_Resp(301, {"Location": "/final"}), _Resp(200, {"Content-Type": "text/html"}, NEWS.encode())])
    a = read_article("http://news.example.com/a/1", s)
    assert s.urls == ["https://news.example.com/a/1", "https://news.example.com/final"]
    assert a.title.startswith("Council")


def test_redirect_to_private_address_is_blocked(monkeypatch):
    def guard(u):
        if "internal" in u:
            raise UnsafeInput("non-public")
        return u
    monkeypatch.setattr(article, "validate_url", guard)
    s = _Session([_Resp(302, {"Location": "https://internal.local/x"})])
    with pytest.raises(UnsafeInput):
        read_article("https://news.example.com/a", s)


def test_non_html_is_rejected(monkeypatch):
    monkeypatch.setattr(article, "validate_url", lambda u: u)
    s = _Session([_Resp(200, {"Content-Type": "application/pdf"}, b"%PDF")])
    with pytest.raises(UnsafeInput):
        read_article("https://x.example.com/f.pdf", s)
