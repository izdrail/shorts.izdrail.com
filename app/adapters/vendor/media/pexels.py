# Vendored from izdrail/videos.izdrail.com (core/), unmodified except this header. Keep in sync via scripts/sync_vendor.sh.
"""
Pexels API Client
Provides access to Pexels video library
"""

import os
from typing import List, Dict, Optional
from pathlib import Path
from .base import BaseMediaAPI, Media, MediaType


class PexelsAPI(BaseMediaAPI):
    """Pexels video search and download API"""

    def __init__(self, api_key: Optional[str] = None):
        super().__init__(api_key or os.getenv("PEXELS_API_KEY", ""))
        if self.api_key:
            self.session.headers.update({"Authorization": self.api_key})

    def search_videos(
        self,
        query: str,
        orientation: str = "portrait",
        per_page: int = 15,
        target_width: int = 1080,
        target_height: int = 1920,
    ) -> List[Dict]:
        """
        Search Pexels for videos

        Args:
            query: Search query
            orientation: Video orientation (portrait, landscape, square)
            per_page: Number of results per page

        Returns:
            List of video metadata dictionaries with 'url' and 'id' keys
        """
        if not self.api_key:
            print("[PexelsAPI] No API key configured")
            return []

        # Check cache
        cache_key = f"{query}_{orientation}_{per_page}"
        if cache_key in self.search_cache:
            return self.search_cache[cache_key]

        try:
            url = "https://api.pexels.com/videos/search"
            params = {
                "query": query,
                "orientation": orientation,
                "per_page": per_page,
                "page": 1,
            }

            response = self.session.get(url, params=params, timeout=10)
            response.raise_for_status()
            data = response.json()

            results = []
            for video in data.get("videos", []):
                # Get the best quality video file
                video_files = video.get("video_files", [])
                if video_files:
                    # Find video closest to target resolution (1080x1920 by default)
                    best_file = min(
                        video_files,
                        key=lambda x: abs(x.get("width", 0) - target_width)
                        + abs(x.get("height", 0) - target_height),
                    )

                    results.append(
                        {
                            "url": best_file.get("link"),
                            "id": video.get("id"),
                            "duration": video.get("duration", 0),
                            "width": best_file.get("width"),
                            "height": best_file.get("height"),
                            "thumbnail": video.get("image"),
                        }
                    )

            # Cache results
            self.search_cache[cache_key] = results
            return results

        except Exception as e:
            print(f"[PexelsAPI] Search error: {e}")
            return []

    def search(
        self,
        query: str,
        media_type: MediaType = MediaType.ANY,
        limit: int = 20,
    ) -> List[Media]:
        """Photo search (Pexels /v1/search). Videos use :meth:`search_videos`."""
        if media_type == MediaType.AUDIO or not self.api_key:
            return []
        cache_key = f"px_photo_{query}_{limit}"
        if cache_key in self.search_cache:
            return self.search_cache[cache_key]
        try:
            response = self.session.get(
                "https://api.pexels.com/v1/search",
                params={"query": query, "orientation": "portrait",
                        "per_page": min(limit, 80), "page": 1},
                timeout=10,
            )
            response.raise_for_status()
            data = response.json()
            results: List[Media] = []
            for photo in data.get("photos", []) or []:
                src = photo.get("src") or {}
                url = src.get("large2x") or src.get("large") or src.get("original")
                if not url:
                    continue
                results.append(
                    Media(
                        url=url,
                        title=photo.get("alt"),
                        creator=photo.get("photographer"),
                        thumbnail_url=src.get("small"),
                        license="Pexels License",
                        license_url="https://www.pexels.com/license/",
                        width=photo.get("width"),
                        height=photo.get("height"),
                        ext=".jpg",
                        provider="Pexels",
                        media_type=MediaType.IMAGE,
                        source="Pexels",
                    )
                )
                if len(results) >= limit:
                    break
            self.search_cache[cache_key] = results
            return results
        except Exception as e:
            print(f"[PexelsAPI] Photo search error: {e}")
            return []

    def download_video(self, video_url: str, output_path: Path) -> bool:
        """
        Download video from Pexels

        Args:
            video_url: URL of the video
            output_path: Path to save the video

        Returns:
            True if successful, False otherwise
        """
        return self._download_file(video_url, output_path)
