"""
Multi-country Firebase RTDB -> GitHub GeoJSON auto-sync bridge.
Processes BOTH:
  - Legacy root Firebase nodes (pending_bumps/approved_bumps/pending_radars/approved_radars/rejected_radars) -> countries/eg/ + root mirror
  - Scoped country nodes (countries/{iso}/...) -> countries/{iso}/

Fixes:
  - Shared sync_country_layer() eliminates missing now_ms/fourteen_days_ms NameError in radars sync.
  - Bumps countries/{iso}/version.json + countries_index.json whenever any bump or radar changes.
  - Explicitly tags merged items with properties.source = "crowdsourced".
  - Optional FIREBASE_DB_SECRET env var for authenticated RTDB reads/deletes.
"""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Set

from sync_common import (
    DEFAULT_MIRROR_ISO,
    REPO_ROOT,
    ensure_country_in_index,
    feature_matches_ids,
    load_blacklist,
    load_countries_index,
    normalize_iso,
    resolve_country_geojson_read_path,
    save_blacklist,
    save_countries_index,
    save_country_geojson,
    update_country_version_manifest,
)

FIREBASE_BASE_URLS = [
    "https://smart-drive-assist-6aecd-default-rtdb.firebaseio.com",
    "https://smart-drive-assist-6aecd-default-rtdb.europe-west1.firebasedatabase.app",
]

FOURTEEN_DAYS_MS = 14 * 24 * 60 * 60 * 1000


def _append_auth(url: str, secret: str) -> str:
    if not secret:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}auth={urllib.parse.quote(secret, safe='')}"


def fetch_firebase_data(secret: str = "") -> Dict[str, Any]:
    for base in FIREBASE_BASE_URLS:
        url = _append_auth(f"{base}/.json", secret)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "MagedFirebaseSync/2.0"})
            with urllib.request.urlopen(req, timeout=15) as response:
                if response.status == 200:
                    data_str = response.read().decode("utf-8")
                    if data_str and data_str != "null":
                        parsed = json.loads(data_str)
                        if isinstance(parsed, dict):
                            print(f"✅ Successfully fetched data from Firebase: {base}")
                            return parsed
        except Exception as e:
            print(f"⚠️ Could not reach {base}: {e}")
    return {}


def delete_firebase_node(node_path: str, secret: str = "", dry_run: bool = False) -> None:
    clean_path = node_path.strip("/")
    if dry_run:
        print(f"[dry-run] Would delete Firebase node: {clean_path}")
        return
    url = _append_auth(f"{FIREBASE_BASE_URLS[0]}/{clean_path}.json", secret)
    try:
        req = urllib.request.Request(url, method="DELETE", headers={"User-Agent": "MagedFirebaseSync/2.0"})
        with urllib.request.urlopen(req, timeout=15) as response:
            if response.status in (200, 204):
                print(f"🔥 Cloud Purge Success: Deleted {clean_path}")
    except Exception as e:
        print(f"⚠️ Could not delete {clean_path} from Firebase: {e}")


def _load_or_empty_geojson(repo_root: str, iso: str, filename: str) -> Dict[str, Any]:
    path = resolve_country_geojson_read_path(repo_root, iso, filename)
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("features"), list):
                return data
        except Exception as e:
            print(f"⚠️ [{iso}] Failed reading {path}, starting fresh: {e}")
    return {"type": "FeatureCollection", "features": []}


def sync_country_layer(
    repo_root: str,
    iso: str,
    fb_section: Dict[str, Any],
    purge_prefix: str,
    kind: str,  # "bumps" or "radars"
    now_ms: Optional[int] = None,
    secret: str = "",
    dry_run: bool = False,
    mirror_assets: bool = True,
) -> bool:
    """
    Merges pending/approved/rejected Firebase items for one country & layer into GitHub GeoJSON.
    Returns True if any feature was added or removed (so caller knows to bump version.json).
    """
    if kind == "bumps":
        filename = "speed_bumps.geojson"
        pending_key, approved_key, rejected_key = "pending_bumps", "approved_bumps", "rejected_bumps"
    elif kind == "radars":
        filename = "radars.geojson"
        pending_key, approved_key, rejected_key = "pending_radars", "approved_radars", "rejected_radars"
    else:
        raise ValueError(f"Unsupported layer kind: {kind!r}")

    pending_map = fb_section.get(pending_key)
    approved_map = fb_section.get(approved_key)
    rejected_map = fb_section.get(rejected_key)
    if not isinstance(pending_map, dict):
        pending_map = {}
    if not isinstance(approved_map, dict):
        approved_map = {}
    if not isinstance(rejected_map, dict):
        rejected_map = {}

    if not pending_map and not approved_map and not rejected_map:
        return False

    ts_now = now_ms if now_ms is not None else int(time.time() * 1000)
    print(f"\n--- [{iso.upper()}] Syncing {kind} (prefix='{purge_prefix}') ---")

    initial_blacklist = load_blacklist(repo_root, iso)
    blacklisted_ids = set(initial_blacklist)
    rejected_ids: Set[str] = {str(k) for k in rejected_map.keys()}
    for rid in list(rejected_ids):
        blacklisted_ids.add(rid)
        blacklisted_ids.add(f"node/{rid}")

    approved_to_add: Dict[str, Dict[str, Any]] = {}
    for item_id, info in pending_map.items():
        if not isinstance(info, dict):
            continue
        status = str(info.get("status", "PENDING")).upper()
        try:
            item_ts = int(info.get("timestamp", ts_now))
        except Exception:
            item_ts = ts_now
        if status == "REJECTED" or (status == "PENDING" and (ts_now - item_ts > FOURTEEN_DAYS_MS)):
            rejected_ids.add(str(item_id))
            blacklisted_ids.add(str(item_id))
            blacklisted_ids.add(f"node/{item_id}")
        elif status == "APPROVED":
            approved_to_add[str(item_id)] = info

    for item_id, info in approved_map.items():
        if isinstance(info, dict):
            approved_to_add[str(item_id)] = info

    geojson = _load_or_empty_geojson(repo_root, iso, filename)
    features = geojson.get("features", [])
    initial_count = len(features)

    ids_to_drop = set(rejected_ids) | set(blacklisted_ids)
    filtered_features: List[Dict[str, Any]] = []
    removed_count = 0
    for feat in features:
        if feature_matches_ids(feat, ids_to_drop):
            print(f"🗑️ [{iso.upper()}] Removing rejected/blacklisted {kind}: {feat.get('id', '')}")
            removed_count += 1
            continue
        filtered_features.append(feat)

    existing_ids: Set[str] = set()
    for feat in filtered_features:
        fid = str(feat.get("id", ""))
        pid = str(feat.get("properties", {}).get("@id", ""))
        for raw in (fid, pid):
            if raw:
                existing_ids.add(raw)
                if raw.startswith("node/"):
                    existing_ids.add(raw[5:])

    added_count = 0
    for item_id, info in approved_to_add.items():
        if item_id in existing_ids or f"node/{item_id}" in existing_ids:
            continue
        lat = info.get("lat")
        lng = info.get("lng")
        if lat is None or lng is None:
            continue
        try:
            lat_f = float(lat)
            lng_f = float(lng)
        except Exception:
            continue

        if kind == "bumps":
            props = {
                "@id": f"node/{item_id}",
                "traffic_calming": "bump",
                "name": str(info.get("name") or "مطب مخصص مؤكد"),
                "source": "crowdsourced",
            }
        else:
            speed = info.get("speed", 90)
            props = {
                "@id": f"node/{item_id}",
                "highway": "speed_camera",
                "maxspeed": str(speed),
                "name": str(info.get("name") or "رادار رصد سرعة مؤكد"),
                "source": "crowdsourced",
            }

        filtered_features.append({
            "type": "Feature",
            "id": f"node/{item_id}",
            "properties": props,
            "geometry": {"type": "Point", "coordinates": [lng_f, lat_f]},
        })
        existing_ids.add(item_id)
        existing_ids.add(f"node/{item_id}")
        added_count += 1
        print(f"➕ [{iso.upper()}] Added approved {kind[:-1]}: {item_id} at ({lat_f}, {lng_f})")

    changed = (added_count > 0) or (removed_count > 0)
    if changed:
        geojson["features"] = filtered_features
        save_country_geojson(repo_root, iso, filename, geojson, mirror_assets=mirror_assets)
    if blacklisted_ids != initial_blacklist:
        save_blacklist(repo_root, iso, blacklisted_ids)

    # Auto-purge processed items from Firebase RTDB
    pfx = f"{purge_prefix.strip('/')}/" if purge_prefix.strip("/") else ""
    for r_id in sorted(rejected_ids):
        delete_firebase_node(f"{pfx}{pending_key}/{r_id}", secret=secret, dry_run=dry_run)
        if kind == "radars":
            delete_firebase_node(f"{pfx}{rejected_key}/{r_id}", secret=secret, dry_run=dry_run)
        elif r_id in rejected_map:
            delete_firebase_node(f"{pfx}{rejected_key}/{r_id}", secret=secret, dry_run=dry_run)
    for a_id in sorted(approved_to_add.keys()):
        delete_firebase_node(f"{pfx}{approved_key}/{a_id}", secret=secret, dry_run=dry_run)
        delete_firebase_node(f"{pfx}{pending_key}/{a_id}", secret=secret, dry_run=dry_run)

    print(
        f"🎉 [{iso.upper()}] {kind} sync done: {initial_count} -> {len(filtered_features)} "
        f"(+{added_count}, -{removed_count}, changed={changed})"
    )
    return changed


def sync_all_countries(
    repo_root: str,
    fb_data: Dict[str, Any],
    now_ms: Optional[int] = None,
    secret: str = "",
    dry_run: bool = False,
    mirror_assets: bool = True,
) -> List[str]:
    """Processes legacy root Egypt nodes and all countries/{iso}/ nodes. Returns list of changed ISOs."""
    index_data = load_countries_index(repo_root)
    changed_isos: Set[str] = set()

    # 1. Legacy root Firebase nodes -> Egypt ("eg") with root mirror preserved
    if any(
        isinstance(fb_data.get(k), dict) and fb_data.get(k)
        for k in ("pending_bumps", "approved_bumps", "rejected_bumps", "pending_radars", "approved_radars", "rejected_radars")
    ):
        eg_changed = False
        eg_changed |= sync_country_layer(
            repo_root, DEFAULT_MIRROR_ISO, fb_data, "", "bumps",
            now_ms=now_ms, secret=secret, dry_run=dry_run, mirror_assets=mirror_assets,
        )
        eg_changed |= sync_country_layer(
            repo_root, DEFAULT_MIRROR_ISO, fb_data, "", "radars",
            now_ms=now_ms, secret=secret, dry_run=dry_run, mirror_assets=mirror_assets,
        )
        if eg_changed:
            changed_isos.add(DEFAULT_MIRROR_ISO)

    # 2. Global countries/{iso}/ nodes
    countries_fb = fb_data.get("countries")
    if isinstance(countries_fb, dict):
        for raw_iso, country_section in sorted(countries_fb.items()):
            iso = normalize_iso(raw_iso)
            if not iso or not isinstance(country_section, dict):
                continue
            ensure_country_in_index(index_data, iso, overpass_enabled=True)
            c_changed = False
            c_changed |= sync_country_layer(
                repo_root, iso, country_section, f"countries/{iso}", "bumps",
                now_ms=now_ms, secret=secret, dry_run=dry_run, mirror_assets=mirror_assets,
            )
            c_changed |= sync_country_layer(
                repo_root, iso, country_section, f"countries/{iso}", "radars",
                now_ms=now_ms, secret=secret, dry_run=dry_run, mirror_assets=mirror_assets,
            )
            if c_changed:
                changed_isos.add(iso)

    for iso in sorted(changed_isos):
        update_country_version_manifest(
            repo_root, iso, index_data=index_data, mirror_assets=mirror_assets
        )
    if changed_isos:
        save_countries_index(repo_root, index_data)

    return sorted(changed_isos)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Multi-country Firebase RTDB -> GitHub sync bridge")
    parser.add_argument("--repo-root", default=REPO_ROOT, help="Repository root path")
    parser.add_argument("--dry-run", action="store_true", help="Do not send DELETE requests to Firebase")
    parser.add_argument("--no-assets-mirror", action="store_true", help="Do not mirror Egypt files to app/src/main/assets")
    args = parser.parse_args(argv)

    secret = os.environ.get("FIREBASE_DB_SECRET", "").strip()
    print("🚀 Starting Multi-Country Firebase -> GitHub Auto-Sync Bridge...")
    fb_data = fetch_firebase_data(secret=secret)
    if not fb_data:
        print("ℹ️ No new data or empty Firebase database. Nothing to sync.")
        return 0

    changed_isos = sync_all_countries(
        os.path.abspath(args.repo_root),
        fb_data,
        secret=secret,
        dry_run=args.dry_run,
        mirror_assets=not args.no_assets_mirror,
    )
    print(f"✅ Sync completed. Changed countries: {changed_isos or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
