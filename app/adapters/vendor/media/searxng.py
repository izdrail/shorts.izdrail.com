# Vendored from izdrail/videos.izdrail.com (core/), adapted to the Media search() interface.
"""
SearXNG Image Search API Client
Searches for images via a SearXNG instance and uses them as static video backgrounds
"""

from typing import List, Dict, Optional
from pathlib import Path
from .base import BaseMediaAPI, Media, MediaType


class SearXNGAPI(BaseMediaAPI):
    """SearXNG-based image search for background generation"""

    def __init__(
        self,
        base_url: str = "https://search.izdrail.com",
        api_key: Optional[str] = None,
    ):
        super().__init__(api_key)
        self.base_url = base_url.rstrip("/")

    def search_videos(
        self, query: str, orientation: str = "portrait", per_page: int = 10
    ) -> List[Dict]:
        # SearXNG serves images only; kept for BaseMediaAPI compatibility.
        return []

    def search(
        self,
        query: str,
        media_type: MediaType = MediaType.ANY,
        limit: int = 20,
    ) -> List[Media]:
        if media_type == MediaType.AUDIO:
            return []
        cache_key = f"sx_{query}_{limit}"
        if cache_key in self.search_cache:
            return self.search_cache[cache_key]

        params = {
            "q": query,
            "format": "json",
            "categories": "images",
            "pageno": 1,
            "safesearch": 0,
            "aspect_ratio": "tall",  # portrait backgrounds for Shorts
        }
        try:
            resp = self.session.get(f"{self.base_url}/search", params=params, timeout=15)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            print(f"[SearXNGAPI] Search error: {e}")
            return []

        results: List[Media] = []
        for item in data.get("results", []) or []:
            img_url = item.get("img_src", "") or item.get("url", "")
            thumbnail = item.get("thumbnail_src") or item.get("thumbnail") or img_url
            if not img_url:
                continue
            if thumbnail and thumbnail.startswith("/"):
                thumbnail = self.base_url + thumbnail
            results.append(
                Media(
                    url=img_url,
                    title=item.get("title"),
                    creator=item.get("source"),
                    thumbnail_url=thumbnail,
                    license=None,  # SearXNG does not expose licence metadata
                    ext=Path(img_url.split("?")[0]).suffix or ".jpg",
                    provider="SearXNG",
                    media_type=MediaType.IMAGE,
                    source="SearXNG",
                )
            )
            if len(results) >= limit:
                break

        self.search_cache[cache_key] = results
        return results

    def download_video(self, video_url: str, output_path: Path) -> bool:
        return self._download_file(video_url, output_path)
