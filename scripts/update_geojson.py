"""
Global multi-country Overpass Turbo -> GitHub GeoJSON updater.
Reads registered countries from countries_index.json, preserves all crowdsourced
features (via sync_common.is_crowdsourced_feature), filters blacklisted nodes so
rejected entries are never resurrected, and bumps per-country version.json.
Never modifies speed_limits.geojson (managed by Map Studio PBF exports).
"""

from __future__ import annotations

import argparse
import json
import os
import time
from typing import Any, Dict, List, Optional, Set

import requests

from sync_common import (
    REPO_ROOT,
    feature_matches_ids,
    is_crowdsourced_feature,
    load_blacklist,
    load_countries_index,
    normalize_iso,
    resolve_country_geojson_read_path,
    save_countries_index,
    save_country_geojson,
    update_country_version_manifest,
)

OVERPASS_ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]

HEADERS = {
    "User-Agent": "MagedSpeedometerUpdater/2.0 (https://github.com/moogaa82-pixel/maged-speedometer-data)",
    "Accept": "application/json",
}


def load_existing_crowdsourced_features(
    repo_root: str,
    iso: str,
    filename: str,
    blacklisted_ids: Set[str],
) -> List[Dict[str, Any]]:
    file_path = resolve_country_geojson_read_path(repo_root, iso, filename)
    custom_features: List[Dict[str, Any]] = []
    if not os.path.isfile(file_path):
        return custom_features
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        for feat in data.get("features", []):
            if not is_crowdsourced_feature(feat):
                continue
            if feature_matches_ids(feat, blacklisted_ids):
                continue
            custom_features.append(feat)
    except Exception as e:
        print(f"⚠️ [{iso}] Could not read existing crowdsourced features from {filename}: {e}")
    return custom_features


def query_overpass_with_retry(ql_query: str, name: str) -> Optional[Dict[str, Any]]:
    print(f"\n==========================================")
    print(f"   Executing Query: {name}")
    print(f"==========================================")

    for attempt in range(1, 4):
        for endpoint in OVERPASS_ENDPOINTS:
            try:
                print(f"[{name}] Attempt {attempt} querying: {endpoint}...")
                response = requests.post(endpoint, data={"data": ql_query}, headers=HEADERS, timeout=120)
                if response.status_code == 200:
                    data = response.json()
                    elements = data.get("elements", [])
                    if len(elements) > 0:
                        print(f"✅ SUCCESS [{name}]: Found {len(elements)} items")
                        return data
                    print(f"⚠️ [{name}] Endpoint {endpoint} returned 0 elements")
                else:
                    print(f"❌ [{name}] Endpoint {endpoint} status: {response.status_code}")
            except Exception as e:
                print(f"❌ [{name}] Exception on {endpoint}: {e}")
            time.sleep(4)
        if attempt < 3:
            print(f"Waiting 10s before retry attempt {attempt + 1} for {name}...")
            time.sleep(10)
    return None


def overpass_to_geojson(
    overpass_data: Optional[Dict[str, Any]],
    blacklisted_ids: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    features: List[Dict[str, Any]] = []
    if not overpass_data or "elements" not in overpass_data:
        return {"type": "FeatureCollection", "features": []}

    bl = blacklisted_ids or set()
    for el in overpass_data["elements"]:
        el_type = el.get("type")
        tags = el.get("tags", {})
        lat = el.get("lat") if el.get("lat") is not None else el.get("center", {}).get("lat")
        lon = el.get("lon") if el.get("lon") is not None else el.get("center", {}).get("lon")
        if lat is None or lon is None:
            continue

        raw_id = f"{el_type}/{el.get('id')}"
        properties = {
            "@id": raw_id,
            "name": tags.get("name", tags.get("name:ar", tags.get("name:en", tags.get("ref", "")))),
            "brand": tags.get("brand", tags.get("operator", "")),
            "maxspeed": tags.get("maxspeed", tags.get("speed", "")),
            "highway": tags.get("highway", ""),
            "amenity": tags.get("amenity", ""),
            "traffic_calming": tags.get("traffic_calming", ""),
        }
        clean_props = {k: v for k, v in properties.items() if v}
        clean_props["@id"] = raw_id
        feat = {
            "type": "Feature",
            "id": raw_id,
            "properties": clean_props,
            "geometry": {"type": "Point", "coordinates": [float(lon), float(lat)]},
        }
        if feature_matches_ids(feat, bl):
            continue
        features.append(feat)

    return {"type": "FeatureCollection", "features": features}


def _merge_crowdsourced(
    repo_root: str,
    iso: str,
    filename: str,
    geojson: Dict[str, Any],
    blacklisted_ids: Set[str],
) -> int:
    existing_custom = load_existing_crowdsourced_features(repo_root, iso, filename, blacklisted_ids)
    existing_ids: Set[str] = set()
    for feat in geojson["features"]:
        fid = str(feat.get("id", ""))
        pid = str(feat.get("properties", {}).get("@id", ""))
        if fid:
            existing_ids.add(fid)
        if pid:
            existing_ids.add(pid)
    added = 0
    for cf in existing_custom:
        cid = str(cf.get("id", ""))
        cpid = str(cf.get("properties", {}).get("@id", ""))
        if (cid and cid in existing_ids) or (cpid and cpid in existing_ids):
            continue
        geojson["features"].append(cf)
        if cid:
            existing_ids.add(cid)
        if cpid:
            existing_ids.add(cpid)
        added += 1
    return added


def _build_queries(iso_upper: str) -> List[Dict[str, Any]]:
    return [
        {
            "label": "Radars",
            "filename": "radars.geojson",
            "preserve_crowdsourced": True,
            "query": f"""
            [out:json][timeout:120];
            area["ISO3166-1"="{iso_upper}"]->.searchArea;
            (
              node["highway"="speed_camera"](area.searchArea);
              node["enforcement"="maxspeed"](area.searchArea);
              way["highway"="speed_camera"](area.searchArea);
              relation["highway"="speed_camera"](area.searchArea);
            );
            out center;
            """,
        },
        {
            "label": "Speed Bumps",
            "filename": "speed_bumps.geojson",
            "preserve_crowdsourced": True,
            "query": f"""
            [out:json][timeout:120];
            area["ISO3166-1"="{iso_upper}"]->.searchArea;
            (
              node["traffic_calming"](area.searchArea);
              node["highway"="speed_bump"](area.searchArea);
              way["traffic_calming"](area.searchArea);
            );
            out center;
            """,
        },
        {
            "label": "Fuel Stations",
            "filename": "fuel.geojson",
            "preserve_crowdsourced": False,
            "query": f"""
            [out:json][timeout:120];
            area["ISO3166-1"="{iso_upper}"]->.searchArea;
            (
              node["amenity"="fuel"](area.searchArea);
              way["amenity"="fuel"](area.searchArea);
              relation["amenity"="fuel"](area.searchArea);
            );
            out center;
            """,
        },
        {
            "label": "Hospitals",
            "filename": "hospital.geojson",
            "preserve_crowdsourced": False,
            "query": f"""
            [out:json][timeout:120];
            area["ISO3166-1"="{iso_upper}"]->.searchArea;
            (
              node["amenity"="hospital"](area.searchArea);
              way["amenity"="hospital"](area.searchArea);
              relation["amenity"="hospital"](area.searchArea);
              node["healthcare"="hospital"](area.searchArea);
              way["healthcare"="hospital"](area.searchArea);
            );
            out center;
            """,
        },
    ]


def update_country(
    repo_root: str,
    iso: str,
    index_data: Dict[str, Any],
    mirror_assets: bool = True,
    delay_seconds: float = 12.0,
) -> int:
    norm_iso = normalize_iso(iso)
    if not norm_iso:
        print(f"⚠️ Skipping invalid ISO code: {iso!r}")
        return 0
    iso_upper = norm_iso.upper()
    blacklisted_ids = load_blacklist(repo_root, norm_iso)
    print(f"\n🌍 Updating country [{iso_upper}] (blacklist={len(blacklisted_ids)})...")

    updated_files = 0
    queries = _build_queries(iso_upper)
    for idx, spec in enumerate(queries):
        data = query_overpass_with_retry(spec["query"], f"{iso_upper} {spec['label']}")
        geojson = overpass_to_geojson(data, blacklisted_ids=blacklisted_ids)
        kept_custom = 0
        if spec["preserve_crowdsourced"] and len(geojson["features"]) > 0:
            kept_custom = _merge_crowdsourced(
                repo_root, norm_iso, spec["filename"], geojson, blacklisted_ids
            )
        if len(geojson["features"]) > 0:
            save_country_geojson(
                repo_root, norm_iso, spec["filename"], geojson, mirror_assets=mirror_assets
            )
            updated_files += 1
            extra = f" (including {kept_custom} crowdsourced)" if spec["preserve_crowdsourced"] else ""
            print(f"🎉 [{iso_upper}] Saved {spec['filename']} ({len(geojson['features'])} items{extra})")
        else:
            print(f"⚠️ [{iso_upper}] Skipping {spec['filename']} write (0 features returned)")
        if delay_seconds > 0 and idx < len(queries) - 1:
            time.sleep(delay_seconds)

    if updated_files > 0:
        update_country_version_manifest(
            repo_root, norm_iso, index_data=index_data, mirror_assets=mirror_assets
        )
    else:
        print(f"⚠️ [{iso_upper}] No datasets updated; keeping version.json unchanged.")
    return updated_files


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Multi-country Overpass GeoJSON updater")
    parser.add_argument("--iso", default="", help="Optional 2-letter ISO code to update one country only")
    parser.add_argument("--repo-root", default=REPO_ROOT, help="Repository root containing countries_index.json")
    parser.add_argument("--no-assets-mirror", action="store_true", help="Do not mirror Egypt files to app/src/main/assets")
    args = parser.parse_args(argv)

    repo_root = os.path.abspath(args.repo_root)
    mirror_assets = not args.no_assets_mirror
    index_data = load_countries_index(repo_root)
    countries_map = index_data.get("countries", {})

    if args.iso.strip():
        target_iso = normalize_iso(args.iso)
        if not target_iso:
            print(f"❌ Invalid --iso value: {args.iso!r}")
            return 2
        targets = [target_iso]
    else:
        targets = [
            norm
            for raw_iso, meta in sorted(countries_map.items())
            if (norm := normalize_iso(raw_iso))
            and (not isinstance(meta, dict) or meta.get("overpass_enabled", True))
        ]

    if not targets:
        print("ℹ️ No enabled countries found in countries_index.json.")
        return 0

    total_updated = 0
    for iso in targets:
        try:
            total_updated += update_country(
                repo_root, iso, index_data=index_data, mirror_assets=mirror_assets
            )
        except Exception as e:
            # Isolate per-country errors so one failure never aborts remaining countries
            print(f"❌ [{iso.upper()}] Failed during Overpass update: {e}")

    if total_updated > 0:
        save_countries_index(repo_root, index_data)
    print(f"\n🎉 Overpass update finished across {len(targets)} country(ies); {total_updated} file(s) saved.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
