"""
Shared stdlib-only helpers for global multi-country GitHub + Firebase data sync.
Single source of truth reused by update_geojson.py, firebase_github_sync.py,
and future Map Studio cloud publishing scripts.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_MIRROR_ISO = "eg"
INDEX_FILENAME = "countries_index.json"
VERSION_FILENAME = "version.json"
BLACKLIST_FILENAME = "blacklisted_nodes.json"
ISO_RE = re.compile(r"^[a-z]{2}$")

CROWDSOURCED_ID_MARKERS = (
    "custom_bump_",
    "custom_radar_",
    "bump_",
    "radar_",
)

DEFAULT_DATASETS = {
    "radars": "radars.geojson",
    "speed_bumps": "speed_bumps.geojson",
    "fuel": "fuel.geojson",
    "hospitals": "hospital.geojson",
}


def utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def normalize_iso(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    s = raw.strip().lower()
    return s if ISO_RE.match(s) else ""


def get_country_dir(repo_root: str, iso: str) -> str:
    norm = normalize_iso(iso)
    if not norm:
        raise ValueError(f"Invalid ISO-3166-1 alpha-2 code: {iso!r}")
    return os.path.join(repo_root, "countries", norm)


def _atomic_write_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def _read_json_if_exists(path: str) -> Optional[Any]:
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _default_egypt_entry(repo_root: str) -> Dict[str, Any]:
    root_ver = _read_json_if_exists(os.path.join(repo_root, VERSION_FILENAME))
    version = "v1.0.2"
    last_updated = "2026-11-21 23:20:03 UTC"
    if isinstance(root_ver, dict):
        version = str(root_ver.get("version") or version)
        last_updated = str(root_ver.get("last_updated") or last_updated)
    return {
        "iso": "eg",
        "iso_upper": "EG",
        "name": "Egypt",
        "name_ar": "مصر",
        "bbox": {
            "min_lat": 21.99,
            "max_lat": 31.70,
            "min_lng": 24.69,
            "max_lng": 36.90,
        },
        "path": "countries/eg",
        "firebase_path": "countries/eg",
        "overpass_enabled": True,
        "version": version,
        "last_updated": last_updated,
    }


def load_countries_index(repo_root: str = REPO_ROOT) -> Dict[str, Any]:
    idx_path = os.path.join(repo_root, INDEX_FILENAME)
    raw = _read_json_if_exists(idx_path)
    if isinstance(raw, dict) and isinstance(raw.get("countries"), dict):
        return raw
    return {
        "schema_version": 1,
        "updated_at_utc": utc_now_str(),
        "default_iso": DEFAULT_MIRROR_ISO,
        "countries": {
            DEFAULT_MIRROR_ISO: _default_egypt_entry(repo_root),
        },
    }


def save_countries_index(repo_root: str, index_data: Dict[str, Any]) -> str:
    index_data.setdefault("schema_version", 1)
    index_data.setdefault("default_iso", DEFAULT_MIRROR_ISO)
    index_data["updated_at_utc"] = utc_now_str()
    idx_path = os.path.join(repo_root, INDEX_FILENAME)
    _atomic_write_json(idx_path, index_data)
    return idx_path


def ensure_country_in_index(
    index_data: Dict[str, Any],
    iso: str,
    name: str = "",
    name_ar: str = "",
    bbox: Optional[Dict[str, float]] = None,
    overpass_enabled: bool = True,
) -> Dict[str, Any]:
    norm = normalize_iso(iso)
    if not norm:
        raise ValueError(f"Invalid ISO code: {iso!r}")
    countries = index_data.setdefault("countries", {})
    entry = countries.get(norm)
    if not isinstance(entry, dict):
        entry = {
            "iso": norm,
            "iso_upper": norm.upper(),
            "name": name or norm.upper(),
            "name_ar": name_ar or name or norm.upper(),
            "bbox": bbox or {},
            "path": f"countries/{norm}",
            "firebase_path": f"countries/{norm}",
            "overpass_enabled": bool(overpass_enabled),
            "version": "v1.0.0",
            "last_updated": "",
        }
        countries[norm] = entry
    else:
        entry.setdefault("iso", norm)
        entry.setdefault("iso_upper", norm.upper())
        entry.setdefault("path", f"countries/{norm}")
        entry.setdefault("firebase_path", f"countries/{norm}")
        if name:
            entry["name"] = name
        if name_ar:
            entry["name_ar"] = name_ar
        if bbox:
            entry["bbox"] = bbox
        entry.setdefault("overpass_enabled", bool(overpass_enabled))
    return entry


def is_crowdsourced_feature(feat: Any) -> bool:
    """True for any community-submitted bump/radar feature that Overpass refreshes must preserve."""
    if not isinstance(feat, dict):
        return False
    props = feat.get("properties")
    if not isinstance(props, dict):
        props = {}
    if str(props.get("source", "")).strip().lower() == "crowdsourced":
        return True
    f_id = str(feat.get("id", "")).lower()
    prop_id = str(props.get("@id", "")).lower()
    for marker in CROWDSOURCED_ID_MARKERS:
        if marker in f_id or marker in prop_id:
            return True
    return False


def feature_matches_ids(feat: Any, id_set: Set[str]) -> bool:
    if not id_set or not isinstance(feat, dict):
        return False
    f_id = str(feat.get("id", ""))
    props = feat.get("properties")
    prop_id = str(props.get("@id", "")) if isinstance(props, dict) else ""
    if f_id in id_set or prop_id in id_set:
        return True
    for raw in (f_id, prop_id):
        if raw.startswith("node/") and raw[5:] in id_set:
            return True
    return False


def load_blacklist(repo_root: str, iso: str) -> Set[str]:
    norm = normalize_iso(iso)
    ids: Set[str] = set()
    if norm:
        country_bl = _read_json_if_exists(os.path.join(get_country_dir(repo_root, norm), BLACKLIST_FILENAME))
        if isinstance(country_bl, list):
            ids.update(str(x) for x in country_bl if x is not None)
    if norm == DEFAULT_MIRROR_ISO:
        root_bl = _read_json_if_exists(os.path.join(repo_root, BLACKLIST_FILENAME))
        if isinstance(root_bl, list):
            ids.update(str(x) for x in root_bl if x is not None)
    return ids


def save_blacklist(repo_root: str, iso: str, blacklisted_ids: Set[str]) -> List[str]:
    norm = normalize_iso(iso)
    payload = sorted(str(x) for x in blacklisted_ids if x)
    written: List[str] = []
    country_path = os.path.join(get_country_dir(repo_root, norm), BLACKLIST_FILENAME)
    _atomic_write_json(country_path, payload)
    written.append(country_path)
    if norm == DEFAULT_MIRROR_ISO:
        root_path = os.path.join(repo_root, BLACKLIST_FILENAME)
        _atomic_write_json(root_path, payload)
        written.append(root_path)
    return written


def resolve_country_geojson_read_path(repo_root: str, iso: str, filename: str) -> str:
    norm = normalize_iso(iso)
    country_path = os.path.join(get_country_dir(repo_root, norm), filename)
    if os.path.isfile(country_path):
        return country_path
    if norm == DEFAULT_MIRROR_ISO:
        root_path = os.path.join(repo_root, filename)
        if os.path.isfile(root_path):
            return root_path
        assets_path = os.path.join(repo_root, "app", "src", "main", "assets", filename)
        if os.path.isfile(assets_path):
            return assets_path
    return country_path


def save_country_geojson(
    repo_root: str,
    iso: str,
    filename: str,
    data: Dict[str, Any],
    mirror_assets: bool = True,
) -> List[str]:
    norm = normalize_iso(iso)
    written: List[str] = []
    targets = [os.path.join(get_country_dir(repo_root, norm), filename)]
    if norm == DEFAULT_MIRROR_ISO:
        targets.append(os.path.join(repo_root, filename))
        if mirror_assets:
            assets_dir = os.path.join(repo_root, "app", "src", "main", "assets")
            if os.path.isdir(assets_dir):
                targets.append(os.path.join(assets_dir, filename))
    for path in targets:
        try:
            _atomic_write_json(path, data)
            written.append(path)
        except Exception as e:
            print(f"⚠️ Could not write to {path}: {e}")
    return written


def bump_semantic_version(v_str: str) -> str:
    v_clean = str(v_str).strip().lstrip("vV")
    parts = v_clean.split(".")
    if len(parts) == 3:
        try:
            return f"v{int(parts[0])}.{int(parts[1])}.{int(parts[2]) + 1}"
        except ValueError:
            pass
    elif len(parts) == 2:
        try:
            return f"v{int(parts[0])}.{int(parts[1])}.1"
        except ValueError:
            pass
    if v_clean.isdigit():
        return f"v1.0.{int(v_clean) + 1}"
    return "v1.0.1"


def update_country_version_manifest(
    repo_root: str,
    iso: str,
    index_data: Optional[Dict[str, Any]] = None,
    mirror_assets: bool = True,
) -> Dict[str, Any]:
    norm = normalize_iso(iso)
    read_path = resolve_country_geojson_read_path(repo_root, norm, VERSION_FILENAME)
    old_data = _read_json_if_exists(read_path)
    old_version = "v1.0.0"
    if isinstance(old_data, dict):
        old_version = str(old_data.get("version") or old_version)
    new_version = bump_semantic_version(old_version)
    now_str = utc_now_str()

    datasets = dict(DEFAULT_DATASETS)
    speed_limits_path = os.path.join(get_country_dir(repo_root, norm), "speed_limits.geojson")
    if os.path.isfile(speed_limits_path):
        datasets["speed_limits"] = "speed_limits.geojson"

    manifest = {
        "iso": norm,
        "version": new_version,
        "last_updated": now_str,
        "datasets": datasets,
    }
    save_country_geojson(repo_root, norm, VERSION_FILENAME, manifest, mirror_assets=mirror_assets)

    if isinstance(index_data, dict):
        entry = ensure_country_in_index(index_data, norm)
        entry["version"] = new_version
        entry["last_updated"] = now_str

    print(f"🚀 Updated {norm}/{VERSION_FILENAME}: {old_version} -> {new_version}")
    return manifest
