"""Model photos for the Jet Finder cards.

Each spreadsheet aircraft has its own generated photographs in Cloudflare R2.
The published catalog maps the aircraft name to those public URLs, exterior
first. Finder cards read this catalog. Seller listings keep their own photos.
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CATALOG_PATH = ROOT / 'static' / 'data' / 'aircraft_model_photos.json'
PUBLIC_BASE_URL = 'https://media.jetschoolusa.com'
PLACEHOLDER = '/static/images/aircraft_placeholder.jpg'

_catalog_cache: dict | None = None
_catalog_mtime: float | None = None


def object_key(aircraft_id: int, shot: int) -> str:
    return f'aircraft/models/{int(aircraft_id)}/{int(shot)}.jpg'


def public_url(aircraft_id: int, shot: int, base_url: str = PUBLIC_BASE_URL) -> str:
    return f"{base_url.rstrip('/')}/{object_key(aircraft_id, shot)}"


def load_catalog(path: Path | None = None) -> dict:
    """Return the published name-to-photos catalog. Missing file means no photos yet."""
    global _catalog_cache, _catalog_mtime
    catalog_path = path or CATALOG_PATH
    if path is None:
        try:
            mtime = catalog_path.stat().st_mtime
        except OSError:
            _catalog_cache = {}
            _catalog_mtime = None
            return {}
        if _catalog_cache is not None and _catalog_mtime == mtime:
            return _catalog_cache
    if not catalog_path.is_file():
        return {}
    try:
        data = json.loads(catalog_path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    if path is None:
        _catalog_cache = data
        _catalog_mtime = catalog_path.stat().st_mtime
    return data


def photos_for(name: str, catalog: dict | None = None) -> list[str]:
    """Public photo URLs for one aircraft name, exterior first."""
    wanted = (name or '').strip()
    if not wanted:
        return []
    records = catalog if catalog is not None else load_catalog()
    entry = records.get(wanted)
    if entry is None:
        lowered = wanted.lower()
        for key, value in records.items():
            if str(key).strip().lower() == lowered:
                entry = value
                break
    if isinstance(entry, dict):
        urls = entry.get('photos') or []
    elif isinstance(entry, list):
        urls = entry
    else:
        urls = []
    cleaned = []
    for url in urls:
        text = str(url or '').strip()
        if text.startswith('https://') or text.startswith('http://') or text.startswith('/'):
            if text not in cleaned:
                cleaned.append(text)
    return cleaned


def attach(row: dict, catalog: dict | None = None) -> dict:
    """Put this model's photos on a finder card. Leave the row alone when none are published."""
    name = str(row.get('aircraft_name') or row.get('name') or row.get('model') or '').strip()
    photos = photos_for(name, catalog)
    if not photos:
        return row
    row['photos'] = photos
    row['image'] = photos[0]
    return row
