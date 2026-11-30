"""Batch 56: 1:1 image-search port from the videos repo - SearXNG (keyless) + Unsplash/Pexels/Pixabay photos (keyed),
wired into ProviderSet keyless-first."""
from app.adapters.vendor.media.base import MediaType
from app.adapters.vendor.media.pexels import PexelsAPI
from app.adapters.vendor.media.pixabay import PixabayAPI
from app.adapters.vendor.media.searxng import SearXNGAPI
from app.adapters.vendor.media.unsplash import UnsplashAPI
from app.services.media.discovery import ProviderSet, media_to_candidate


class _Resp:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status
    def json(self):
        return self._data
    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")


class _Session:
    """records calls, returns canned payloads by URL fragment"""
    def __init__(self, payloads, status=200):
        self.payloads, self.status, self.calls = payloads, status, []
        self.headers = {}
    def get(self, url, params=None, timeout=None, **kw):
        self.calls.append((url, params))
        for frag, data in self.payloads.items():
            if frag in url:
                return _Resp(data, self.status)
        return _Resp({}, self.status)


def _stub(api, payloads, status=200):
    s = _Session(payloads, status)
    api.session = s
    return s


def test_searxng_maps_results_and_caches():
    api = SearXNGAPI("https://search.example")
    s = _stub(api, {"search.example": {"results": [
        {"img_src": "https://img.example/a.jpg", "title": "A", "thumbnail_src": "/thumb/a.jpg", "source": "flickr"},
        {"img_src": "", "title": "no url"},
        {"img_src": "https://img.example/b.png?x=1", "title": "B"},
    ]}})
    out = api.search("moon craters", media_type=MediaType.IMAGE, limit=10)
    assert len(out) == 2 and out[0].url == "https://img.example/a.jpg"
    assert out[0].thumbnail_url == "https://search.example/thumb/a.jpg"  # relative thumb absolutised
    assert out[0].media_type == MediaType.IMAGE and out[0].provider == "SearXNG"
    assert out[1].ext == ".png"
    api.search("moon craters", media_type=MediaType.IMAGE, limit=10)
    assert len(s.calls) == 1  # cache hit
    assert api.search("moon craters", media_type=MediaType.AUDIO) == []


def test_searxng_failure_returns_empty():
    api = SearXNGAPI("https://search.example")
    _stub(api, {"search.example": {}}, status=500)
    assert api.search("anything") == []


def test_unsplash_requires_key_and_maps():
    assert UnsplashAPI("").search("moon") == []  # no key -> no calls
    api = UnsplashAPI("k")
    s = _stub(api, {"search/photos": {"results": [
        {"urls": {"regular": "https://u.example/r.jpg", "thumb": "https://u.example/t.jpg"},
         "alt_description": "crater", "user": {"name": "Ana"}, "width": 3000, "height": 4000},
    ]}})
    out = api.search("moon", media_type=MediaType.IMAGE, limit=5)
    assert len(out) == 1 and out[0].creator == "Ana" and out[0].license == "Unsplash License"
    assert s.calls[0][1]["orientation"] == "portrait" and s.calls[0][1]["client_id"] == "k"


def test_pexels_photo_search_maps():
    api = PexelsAPI("k")
    _stub(api, {"v1/search": {"photos": [
        {"src": {"large2x": "https://p.example/l.jpg", "small": "https://p.example/s.jpg"},
         "alt": "moon", "photographer": "Bo", "width": 1000, "height": 1500},
    ]}})
    out = api.search("moon", media_type=MediaType.IMAGE, limit=5)
    assert len(out) == 1 and out[0].url == "https://p.example/l.jpg"
    assert out[0].creator == "Bo" and out[0].media_type == MediaType.IMAGE
    assert PexelsAPI("").search("moon") == []


def test_pixabay_photo_search_maps():
    api = PixabayAPI("k")
    _stub(api, {"pixabay.com/api": {"hits": [
        {"largeImageURL": "https://pb.example/l.jpg", "previewURL": "https://pb.example/p.jpg",
         "tags": "moon, night", "user": "Cy", "imageWidth": 900, "imageHeight": 1600},
    ]}})
    out = api.search("moon", media_type=MediaType.IMAGE, limit=5)
    assert len(out) == 1 and out[0].url == "https://pb.example/l.jpg" and out[0].creator == "Cy"
    assert PixabayAPI("").search("moon") == []


def test_providerset_keyless_first_and_keyed_activation(settings):
    ps = ProviderSet(settings)  # settings fixture has no keys
    assert list(ps.providers)[:3] == ["wikimedia", "openverse", "searxng"]
    assert "pexels" not in ps.providers and "unsplash" not in ps.providers
    s2 = settings.model_copy(update={"pexels_api_key": "pk", "pixabay_api_key": "qk", "unsplash_access_key": "uk"})
    ps2 = ProviderSet(s2)
    assert list(ps2.providers)[:4] == ["wikimedia", "openverse", "searxng", "internet_archive"]
    assert set(ps2.providers) == {"wikimedia", "openverse", "searxng", "internet_archive", "pexels", "pixabay", "unsplash"}


def test_providerset_search_tolerates_failures(settings):
    ps = ProviderSet(settings)
    calls = {}
    class _Boom:
        def search(self, q, media_type=None, limit=8):
            raise RuntimeError("down")
    class _Ok:
        def search(self, q, media_type=None, limit=8):
            from app.adapters.vendor.media.base import Media
            return [Media(url="https://ok.example/x.jpg", ext=".jpg", media_type=MediaType.IMAGE, provider="Ok")]
    ps.providers = {"boom": _Boom(), "ok": _Ok()}
    out = ps.search("moon", limit=4)
    assert len(out) == 1 and out[0].url == "https://ok.example/x.jpg"


def test_media_to_candidate_accepts_unlicensed_searxng_hit():
    m = SearXNGAPI("https://s.example")
    from app.adapters.vendor.media.base import Media
    c = media_to_candidate(Media(url="https://img.example/a.jpg", ext=".jpg",
                                 media_type=MediaType.IMAGE, provider="SearXNG"))
    assert c and c.license == "" and c.source == "SearXNG"
