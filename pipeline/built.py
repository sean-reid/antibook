"""
pipeline/built.py

Which books dist/ already holds at the current antonym map version.
"""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAP_PATH = ROOT / "data" / "antonym-map.json"
DIST_BOOKS = ROOT / "dist" / "books"


def get_map_version() -> str:
    """Content hash of antonym-map.json; a file mtime changes on every checkout."""
    if MAP_PATH.exists():
        return hashlib.sha256(MAP_PATH.read_bytes()).hexdigest()[:12]
    return "unknown"


def is_built(book_id: int, map_version: str) -> bool:
    meta_path = DIST_BOOKS / str(book_id) / "meta.json"
    if not meta_path.exists():
        return False
    try:
        return json.loads(meta_path.read_text(encoding="utf-8")).get("map_version") == map_version
    except ValueError:
        return False
