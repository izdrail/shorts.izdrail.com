"""Read a news article or product page so a short can be made from a link: title, text, and related images.
Fetching is guarded: https only, public addresses only (every redirect hop re-checked), capped size and time."""
from __future__ import annotations
import json
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import requests

from app.services.media.safety import UnsafeInput, validate_url

MAX_HTML = 2 * 1024 * 1024
MAX_HOPS = 4
UA = "Mozilla/5.0 (compatible; shorts-studio/0.1; +https://shorts.izdrail.com)"
URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.I)
SKIP_IMG = re.compile(r"(sprite|logo|icon|avatar|pixel|tracking|spacer|badge|banner-ad|/ads?/|1x1|\.svg|\.gif)", re.I)
SKIP_HOSTS = ("youtube.com", "youtu.be", "music.youtube.com")  # chat treats these as music links


@dataclass
class Article:
    url: str
    title: str = ""
    description: str = ""
    site: str = ""
    kind: str = "article"  # article | product
    text: str = ""
    images: list[str] = field(default_factory=list)  # best first, absolute https URLs, de-duplicated

    def brief(self, limit: int = 3500) -> str:
        """Plain text the script writer can work from."""
        parts = [self.title, self.description, self.text]
        return "\n\n".join(p for p in parts if p)[:limit]


def find_link(text: str) -> str | None:
    """First http(s) link in a chat message that is not a YouTube (music) link."""
    for m in URL_RE.finditer(text or ""):
        url = m.group(0).rstrip(".,;:!?")
        host = (urlparse(url).hostname or "").lower()
        if not any(host == h or host.endswith("." + h) for h in SKIP_HOSTS):
            return url
    return None


class _Page(HTMLParser):
    def __init__(self, base: str):
        super().__init__(convert_charrefs=True)
        self.base, self.meta, self.imgs, self.paras, self.ld = base, {}, [], [], []
        self._tag, self._buf, self._skip, self._title = None, [], 0, ""

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag in ("script", "style", "noscript", "nav", "footer", "header", "aside", "form"):
            if tag == "script" and a.get("type") == "application/ld+json":
                self._tag = "ld"
                self._buf = []
            else:
                self._skip += 1
            return
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key and a.get("content"):
                self.meta.setdefault(key, a["content"].strip())
                if key in ("og:image", "twitter:image"):
                    self.imgs.insert(0, a["content"].strip())
        elif tag == "img" and not self._skip:
            src = a.get("src") or a.get("data-src") or a.get("data-lazy-src") or ""
            srcset = a.get("srcset") or a.get("data-srcset") or ""
            if srcset:  # take the largest candidate
                best = sorted((c.split() for c in srcset.split(",") if c.strip()), key=lambda c: int(re.sub(r"\D", "", c[1]) or 0) if len(c) > 1 else 0)
                if best:
                    src = best[-1][0]
            w, h = re.sub(r"\D", "", a.get("width", "")), re.sub(r"\D", "", a.get("height", ""))
            if src and not (w and h and (int(w) < 200 or int(h) < 120)):
                self.imgs.append(src.strip())
        elif tag == "link" and a.get("rel") == "image_src" and a.get("href"):
            self.imgs.append(a["href"].strip())
        elif tag in ("title", "p", "h1"):
            self._tag, self._buf = tag, []

    def handle_endtag(self, tag):
        if tag == "script" and self._tag == "ld":
            self.ld.append("".join(self._buf))
            self._tag = None
        elif tag in ("script", "style", "noscript", "nav", "footer", "header", "aside", "form"):
            self._skip = max(0, self._skip - 1)
        elif tag == self._tag:
            text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
            if tag == "title":
                self._title = text
            elif tag == "h1" and text and not self.meta.get("_h1"):
                self.meta["_h1"] = text
            elif tag == "p" and len(text) >= 60 and not self._skip:
                self.paras.append(text)
            self._tag = None

    def handle_data(self, data):
        if self._tag:
            self._buf.append(data)


def _ld_items(blobs: list[str]):
    for raw in blobs:
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        stack = [data]
        while stack:
            d = stack.pop()
            if isinstance(d, list):
                stack.extend(d)
            elif isinstance(d, dict):
                stack.extend(d.get("@graph", []) if isinstance(d.get("@graph"), list) else [])
                yield d


def parse_page(html: str, url: str) -> Article:
    p = _Page(url)
    p.feed(html)
    m = p.meta
    art = Article(url=url, site=m.get("og:site_name") or (urlparse(url).hostname or "").removeprefix("www."))
    art.title = m.get("og:title") or m.get("twitter:title") or m.get("_h1") or p._title
    art.description = m.get("og:description") or m.get("description") or m.get("twitter:description") or ""
    imgs = list(p.imgs)
    for d in _ld_items(p.ld):
        types = d.get("@type")
        types = [types] if isinstance(types, str) else (types or [])
        if "Product" in types:
            art.kind = "product"
            if d.get("name") and not (m.get("og:title") or m.get("twitter:title")):
                art.title = str(d["name"])
            art.description = art.description or str(d.get("description", ""))
        pic = d.get("image")
        pic = pic if isinstance(pic, list) else [pic]
        for i in pic:
            i = i.get("url") if isinstance(i, dict) else i
            if isinstance(i, str):
                imgs.append(i)
    if m.get("og:type", "").startswith("product") or m.get("product:price:amount"):
        art.kind = "product"
    art.text = " ".join(p.paras)[:6000]
    seen, out = set(), []
    for src in imgs:
        full = urljoin(url, src)
        if not full.startswith("https://") or SKIP_IMG.search(full):
            continue
        key = full.split("?")[0]
        if key not in seen:
            seen.add(key)
            out.append(full)
    art.images = out[:12]
    return art


def fetch_page(url: str, session=requests) -> tuple[str, str]:
    """GET the page as HTML text. Returns (final_url, html). Raises UnsafeInput or requests errors."""
    for _ in range(MAX_HOPS + 1):
        validate_url(url)
        with session.get(url, headers={"User-Agent": UA, "Accept": "text/html,*/*;q=0.5"}, timeout=15,
                         stream=True, allow_redirects=False) as r:
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                url = urljoin(url, r.headers["Location"])
                continue
            r.raise_for_status()
            if "html" not in r.headers.get("Content-Type", "html").lower():
                raise UnsafeInput("that link is not a web page")
            body = b""
            for chunk in r.iter_content(65536):
                body += chunk
                if len(body) > MAX_HTML:
                    break
            enc = r.encoding or "utf-8"
            return url, body[:MAX_HTML].decode(enc, errors="replace")
    raise UnsafeInput("too many redirects")


def read_article(url: str, session=requests) -> Article:
    if url.lower().startswith("http://"):
        url = "https://" + url[7:]  # downloads are https only
    final, html = fetch_page(url, session)
    return parse_page(html, final)
