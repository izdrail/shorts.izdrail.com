# Vendored from izdrail/videos.izdrail.com (core/), adapted to the Media search() interface.
"""
Unsplash API Client
Photo search for static video backgrounds (portrait orientation preferred).
"""

import os
from typing import List, Optional
from pathlib import Path
from .base import BaseMediaAPI, Media, MediaType


class UnsplashAPI(BaseMediaAPI):
    """Unsplash photo search. Free with an access key; portrait photos suit Shorts."""

    def __init__(self, access_key: Optional[str] = None):
        super().__init__(access_key or os.getenv("UNSPLASH_ACCESS_KEY", ""))
        self.base_url = "https://api.unsplash.com"

    def capabilities(self):
        caps = super().capabilities()
        caps["requires_key"] = not bool(self.api_key)  # no key -> not eligible
        return caps

    def search_videos(self, query, orientation="portrait", per_page=15):
        return []  # photos only

    def search(
        self,
        query: str,
        media_type: MediaType = MediaType.ANY,
        limit: int = 20,
    ) -> List[Media]:
        if media_type == MediaType.AUDIO or not self.api_key:
            return []
        cache_key = f"un_{query}_{limit}"
        if cache_key in self.search_cache:
            return self.search_cache[cache_key]

        try:
            resp = self.session.get(
                f"{self.base_url}/search/photos",
                params={"query": query, "per_page": min(limit, 30),
                        "client_id": self.api_key, "orientation": "portrait"},
                timeout=15,
            )
            if resp.status_code != 200:
                print(f"[UnsplashAPI] Search failed ({resp.status_code})")
                return []
            data = resp.json()
        except Exception as e:
            print(f"[UnsplashAPI] Search error: {e}")
            return []

        results: List[Media] = []
        for item in data.get("results", []) or []:
            img_url = (item.get("urls") or {}).get("regular")
            if not img_url:
                continue
            user = item.get("user") or {}
            results.append(
                Media(
                    url=img_url,
                    title=item.get("alt_description") or item.get("description"),
                    creator=user.get("name"),
                    thumbnail_url=(item.get("urls") or {}).get("thumb"),
                    license="Unsplash License",
                    license_url="https://unsplash.com/license",
                    attribution=None,
                    width=item.get("width"),
                    height=item.get("height"),
                    ext=".jpg",
                    provider="Unsplash",
                    media_type=MediaType.IMAGE,
                    source="Unsplash",
                )
            )
            if len(results) >= limit:
                break

        self.search_cache[cache_key] = results
        return results

    def download_video(self, video_url: str, output_path: Path) -> bool:
        return self._download_file(video_url, output_path)
