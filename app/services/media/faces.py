"""Optional prominent-face check for stock photos (identifiable people are not wanted in the shorts).

Uses OpenCV's bundled Haar cascade when opencv-python-headless is installed (`pip install .[faces]`). Without it the check is
skipped and returns False, so nothing breaks and nothing is rejected on this ground."""
from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger(__name__)
MIN_FACE_FRACTION = 0.035  # face box area / image area; smaller faces (crowds, distant figures) are tolerated
_cascade = None
_warned = False


def available() -> bool:
    try:
        import cv2  # noqa: F401
        return True
    except ImportError:
        return False


def has_prominent_face(path: str | Path) -> bool:
    global _cascade, _warned
    try:
        import cv2
    except ImportError:
        if not _warned:
            _warned = True
            log.info("face check skipped: opencv-python-headless not installed")
        return False
    try:
        if _cascade is None:
            _cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        img = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
        if img is None:
            return False
        h, w = img.shape[:2]
        scale = 640 / max(h, w)
        if scale < 1:
            img = cv2.resize(img, (int(w * scale), int(h * scale)))
            h, w = img.shape[:2]
        faces = _cascade.detectMultiScale(img, scaleFactor=1.1, minNeighbors=6, minSize=(int(min(h, w) * 0.12),) * 2)
        return any((fw * fh) / (w * h) >= MIN_FACE_FRACTION for (_x, _y, fw, fh) in faces)
    except Exception as exc:  # a detector failure must never break rendering
        log.info("face check failed: %s", exc)
        return False
