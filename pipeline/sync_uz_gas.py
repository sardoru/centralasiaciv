"""Merge and deduplicate Uzbekistan gas system data from `uzbekistan-gas-atlas` and `uzbekistan-gas-map`.

Reads both sibling repositories (when present locally) and emits a single canonical,
deduplicated dataset at `pipeline/uz_gas_data.json` with a full deduplication audit log.

Usage:
    uv run --group build python -m pipeline.sync_uz_gas
"""

from __future__ import annotations

import html
import json
import math
import re
import subprocess
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT_PATH = HERE / "uz_gas_data.json"

DEFAULT_ATLAS_DIR = Path.home() / "uzbekistan-gas-atlas"
DEFAULT_MAP_DIR = Path.home() / "uzbekistan-gas-map"


def _load_gas_atlas(atlas_dir: Path) -> dict[str, Any]:
    """Evaluate uzbekistan-gas-atlas JS data modules into a plain dict via Node."""
    src_dir = atlas_dir / "src"
    files = ["d_pipes.js", "d_stations.js", "d_fields.js", "d_storage.js", "d_meta.js"]
    js = (
        "const fs = require('fs');\n"
        f"const base = {json.dumps(str(src_dir))};\n"
        f"const files = {json.dumps(files)};\n"
        "const combined = files.map(f => fs.readFileSync(base + '/' + f, 'utf8')).join('\\n;\\n');\n"
        "const D = {};\n"
        "new Function('D', combined)(D);\n"
        "process.stdout.write(JSON.stringify(D));\n"
    )
    proc = subprocess.run(["node", "-e", js], check=True, capture_output=True, text=True)
    return json.loads(proc.stdout)


def _load_gas_map(map_dir: Path) -> dict[str, Any]:
    """Load uzbekistan-gas-map data/dataset.json (supporting both root and worktree checkout)."""
    candidates = [
        map_dir / "data" / "dataset.json",
        map_dir / ".claude" / "worktrees" / "gas-map" / "data" / "dataset.json",
    ]
    for p in candidates:
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    raise FileNotFoundError(f"Could not find dataset.json in {map_dir}")


def _haversine_km(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _gm_facts(feat: dict[str, Any] | None, attr: str) -> list[dict[str, Any]]:
    if not feat:
        return []
    return [fa for fa in feat.get("facts", []) if fa.get("attr") == attr and fa.get("value") is not None]


def _gm_first(feat: dict[str, Any] | None, attr: str) -> dict[str, Any] | None:
    vals = _gm_facts(feat, attr)
    return vals[0] if vals else None


def _pick_coords(
    atlas_lon: float,
    atlas_lat: float,
    gm_feat: dict[str, Any] | None,
    max_shift_km: float = 30.0,
) -> tuple[float, float, str]:
    """Prefer surveyed coordinates from gas-map when close to gas-atlas; otherwise keep gas-atlas."""
    if gm_feat:
        geom = gm_feat.get("geometry") or {}
        coords = geom.get("coordinates")
        conf = geom.get("confidence") or "none"
        if geom.get("type") == "Point" and isinstance(coords, list) and len(coords) == 2:
            glon, glat = float(coords[0]), float(coords[1])
            dist = _haversine_km(atlas_lon, atlas_lat, glon, glat)
            if conf == "surveyed" and dist <= max_shift_km:
                return round(glon, 5), round(glat, 5), "surveyed"
    return round(float(atlas_lon), 5), round(float(atlas_lat), 5), "atlas"


def _atlas_fact(item: dict[str, Any], key_prefix: str) -> str | None:
    for k, v in item.get("facts") or []:
        if k.lower().startswith(key_prefix.lower()):
            return html.unescape(str(v)).strip()
    return None


def _first_sentence(text: str | None, max_len: int = 95) -> str:
    if not text:
        return ""
    s = html.unescape(text).strip()
    if s.lower().startswith("not published"):
        return ""
    # Split only on sentence boundary (period followed by space or end), never on decimals like 13.2
    s = re.split(r"\.\s+", s)[0].rstrip(".")
    if len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    return s


def _title_facility(name: str) -> str:
    s = html.unescape(name).strip()
    replacements = {
        "gas processing plant": "Gas Processing Plant",
        "gas processing complex": "Gas Processing Complex",
        "gas processing": "Gas Processing Plant",
        "gas-chemical complex": "Gas-Chemical Complex",
        "gas treatment plant": "Gas Treatment Plant",
        "underground storage": "Underground Gas Storage",
        "storage (planned)": "Underground Gas Storage (Planned)",
    }
    for old, new in replacements.items():
        if old in s:
            s = s.replace(old, new)
            break
    return s


def _parse_depletion_from_text(text: str | None) -> float | None:
    if not text:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
    return float(m.group(1)) if m else None


# Canonical 1-to-1 / N-to-1 deduplication maps between gas-atlas and gas-map
FIELD_MAP: dict[str, list[str]] = {
    "f-gazli": ["field-gazli"],
    "f-uchkyr": ["field-uchkyr"],
    "f-dayakhatyn": ["field-dayakhotin"],
    "f-tailak": ["field-taylyak"],
    "f-condor": ["field-kumli"],
    "f-kandym": ["field-kandym"],
    "f-kuvachi": ["field-kuvachi-alat"],
    "f-khauzak": ["field-khauzak", "field-shady"],
    "f-nsr": ["field-khodzhasayat"],
    "f-dengizkul": ["field-dengizkul"],
    "f-kemachi": ["field-south-kemachi"],
    "f-urtabulak": ["field-urtabulak"],
    "f-samantepe": ["field-samantepe"],
    "f-zevardy": ["field-zevarda"],
    "f-alan": ["field-alan"],
    "f-kokdumalak": ["field-kokdumalak"],
    "f-pamuk": ["field-pamuk"],
    "f-kultak": ["field-kultak"],
    "f-mubarek": ["field-mubarek"],
    "f-shurtan": ["field-shurtan"],
    "f-tandyrcha": ["field-south-tandyrcha"],
    "f-gissarjv": ["field-beshkent"],
    "f-karatepa": ["field-karatepa"],
    "f-epsilon": ["field-ayzavat"],
    "f-gissar": ["field-dzharkuduk-yangi-kyzylcha"],
    "f-gumbulak": ["field-gumbulak"],
    "f-adamtash": ["field-adamtash"],
    "f-m25": ["field-m-25", "plant-m25-gas-chemical-complex"],
    "f-surgil": ["field-surgil"],
    "f-nberdakh": ["field-north-berdakh"],
    "f-eberdakh": ["field-east-berdakh", "compressor-east-berdakh-bcs"],
    "f-urga": ["field-urga"],
    "f-akchalak": ["field-akchalak"],
    "f-kuanysh": ["field-kuanysh"],
    "f-muynak": ["field-muynak"],
    "f-shege": ["field-shege"],
    "f-dzhel": ["field-dzhel"],
    "f-shakhpakhty": ["field-shakhpakhty"],
}

PROCESSING_MAP: dict[str, tuple[str | None, float | None, str]] = {
    # atlas_id -> (gas_map_id, capacity_or_feed_bcm_yr, category)
    "pl-mubarek": ("plant-mubarek-gpp", 30.0, "gas_processing"),
    "pl-shurtan-gpp": ("plant-shurtan-ngdu-gas-treatment", 20.0, "gas_processing"),
    "pl-kandym": ("plant-kandym-gpc", 8.1, "gas_processing"),
    "pl-gazli": ("plant-gazli-gas-processing", 4.5, "gas_processing"),
    "pl-ustyurt": ("plant-ustyurt-gcc", 4.5, "gas_chemical"),
    "pl-dzharkuduk": (None, 4.4, "gas_processing"),
    "pl-shurtan-gcc": ("plant-shurtan-gcc", 4.0, "gas_chemical"),
    "pl-gtl": ("plant-uzbekistan-gtl", 3.6, "gtl"),
    "pl-mto": ("plant-gcc-mto", 1.3, "gas_chemical"),
    "pw-navoiyazot": ("plant-navoiyazot", 1.15, "fertilizer"),
    "pw-ferganaazot": ("plant-fargonaazot", 0.52, "fertilizer"),
    "pw-maxam": ("plant-maxam-chirchiq", 0.48, "fertilizer"),
}

STORAGE_MAP: dict[str, str] = {
    "ugs-gazli": "storage-gazli",
    "ugs-khodjaabad": "storage-khodjaabad",
    "ugs-sokh": "storage-north-sokh",
    "ugs-korabayir": "storage-koson",
}

# Power stations: map each gas-map power station to its parent gas-atlas hub (for enrichment & dedup)
POWER_MAP: dict[str, dict[str, Any]] = {
    "plant-power-sirdaryo": {
        "name": "Syrdarya Thermal Power Plant (Shirin)",
        "atlas_id": "pw-syrdarya",
        "mw": 3200,
        "status": "operating",
        "detail": "3,200 MW steam gas power plant (1972–81, Shirin); est. 3.5–4.4 bcm/yr gas demand (Thermal Power Stations JSC)",
    },
    "plant-power-acwa-power-sirdaryo-i": {
        "name": "ACWA Power Sirdaryo I CCGT",
        "atlas_id": "pw-syrdarya",
        "mw": 1500,
        "status": "operating",
        "detail": "1,500 MW combined-cycle gas plant (ACWA Power 51% / Silk Road Fund 49%, online Dec 2024); est. 1.8 bcm/yr",
    },
    "plant-power-sirdaryo-ii": {
        "name": "Syrdarya-2 CCGT (EDF / Nebras / Sojitz)",
        "atlas_id": "pw-syrdarya",
        "mw": 1573,
        "status": "commissioning",
        "detail": "1,573 MW combined-cycle gas plant (EDF, Nebras, Sojitz, Kyuden), Shirin; launched Aug 2026 (commissioning)",
    },
    "plant-power-talimarjan": {
        "name": "Talimarjan Thermal Power Plant",
        "atlas_id": "pw-talimarjan",
        "mw": 2765,
        "status": "operating",
        "detail": "2,765 MW gas power complex (800 MW steam + 1,965 MW CCGT; TAQA/Mubadala JV on CCGT units), Kashkadarya",
    },
    "plant-power-talimercan-combined-cycle": {
        "name": "Aksa Enerji Talimarjan CCPP",
        "atlas_id": "pw-talimarjan",
        "mw": 430,
        "status": "operating",
        "detail": "430 MW gas-engine power plant (Aksa Enerji), Kashkadarya; est. 0.65 bcm/yr gas demand",
    },
    "plant-power-navoi": {
        "name": "Navoi Thermal Power Plant",
        "atlas_id": "pw-navoi",
        "mw": 2151,
        "status": "operating",
        "detail": "2,151 MW gas CCGT & steam plant (650 MW CCGT-3 under construction); est. 1.9–2.2 bcm/yr gas demand",
    },
    "plant-power-tashkent": {
        "name": "Tashkent Thermal Power Plant (Kibray)",
        "atlas_id": "pw-tashkent",
        "mw": 1860,
        "status": "operating",
        "detail": "1,860 MW gas steam & CCGT power station (Kibray, Tashkent); est. 1.6–2.0 bcm/yr gas demand",
    },
    "plant-power-tashkent-aksa": {
        "name": "Aksa Enerji Tashkent",
        "atlas_id": "pw-tashkent",
        "mw": 470,
        "status": "operating",
        "detail": "470 MW gas-engine & CCGT power plant (Aksa Enerji), Tashkent region; est. 0.75 bcm/yr gas demand",
    },
    "plant-power-cengiz-enerji-tashkent": {
        "name": "Cengiz Enerji Tashkent CCGT",
        "atlas_id": "pw-cengiz-jizzakh",
        "mw": 240,
        "status": "operating",
        "detail": "240 MW combined-cycle gas plant (Cengiz Enerji / Cenergo, online 2022), Tashkent region; est. 0.4 bcm/yr",
    },
    "plant-power-cengiz-energji-sirdaryo": {
        "name": "Cengiz Enerji Sirdaryo (Khavast)",
        "atlas_id": "pw-cengiz-jizzakh",
        "mw": 220,
        "status": "operating",
        "detail": "220 MW gas-engine power plant (Cengiz Enerji / Cenergo, online 2022), Khavast, Syrdarya; est. 0.37 bcm/yr",
    },
    "plant-power-surkhandarya": {
        "name": "Surkhandarya CCGT (Angor)",
        "atlas_id": "pw-surkhan",
        "mw": 1560,
        "status": "construction",
        "detail": "1,560 MW combined-cycle gas plant under construction (Stone City Energy, ~75% built Oct 2026); est. 2.0 bcm/yr",
    },
    "plant-power-takhiatash": {
        "name": "Takhiatash Thermal Power Plant",
        "atlas_id": "pw-takhiatash",
        "mw": 980,
        "status": "operating",
        "detail": "980 MW gas CCGT (2×280 MW) & steam (2×210 MW) plant; est. 1.0 bcm/yr, main power load in Karakalpakstan",
    },
    "plant-power-turakurgan": {
        "name": "Turakurgan CCGT Power Plant",
        "atlas_id": "pw-turakurgan",
        "mw": 900,
        "status": "operating",
        "detail": "900 MW combined-cycle gas plant (online 2019–20, Namangan); est. 1.1–1.3 bcm/yr, largest load in Fergana Valley",
    },
    "plant-power-jizzakh-combined-cycle-gas-turbine": {
        "name": "Cengiz Enerji Jizzakh CCGT",
        "atlas_id": "pw-cengiz-jizzakh",
        "mw": 550,
        "status": "construction",
        "detail": "550 MW combined-cycle gas plant under construction (Cengiz Enerji, target 2027); est. 0.75 bcm/yr",
    },
    "plant-power-fergana": {
        "name": "Fergana CHP Thermal Power Plant",
        "atlas_id": "pw-ferganaazot",
        "mw": 329,
        "status": "operating",
        "detail": "329 MW gas-fired heat & power plant (Thermal Power Stations JSC; 100 MW expansion under construction), Fergana",
    },
    "plant-power-bukhara": {
        "name": "Aksa Enerji Bukhara",
        "atlas_id": "pw-aksa-bukhara",
        "mw": 270,
        "status": "operating",
        "detail": "270 MW gas-engine power plant (Aksa Enerji, online 2021), Bukhara; est. 0.5 bcm/yr gas demand",
    },
    "plant-power-yangiaryk": {
        "name": "Odaş Enerji Khorezm (Yangiaryk)",
        "atlas_id": "pw-odas",
        "mw": 174,
        "status": "operating",
        "detail": "174 MW gas-engine power plant (Odaş Enerji), Yangiaryk, Khorezm; est. 0.3 bcm/yr gas demand",
    },
    "plant-power-yunusabad": {
        "name": "Yunusabad Gas Cogeneration Plant",
        "atlas_id": None,
        "mw": 100,
        "status": "operating",
        "detail": "100 MW gas-fired cogeneration & district heating plant, Tashkent",
    },
}

# WRI UZ thermal stations superseded by the deduplicated 2026 gas power fleet above
SUPERSEDED_WRI_UZ_PLANTS = [
    "Syrdarya",
    "Talimardjan",
    "Navoi",
    "Tashkent",
    "Takhiatash",
    "Fergana",
]

# Pipeline corridor deduplication: atlas corridor id -> list of gas-map pipeline ids collapsed into it
PIPELINE_MAP: dict[str, list[str]] = {
    "p-cac-rev": ["pipeline-cac-4", "pipeline-cac-5", "pipeline-khiva-beyneu"],
    "p-cac-south": ["pipeline-cac-1", "pipeline-cac-2"],
    "p-cac-gazli": ["pipeline-gazli-sarymay"],
    "p-bu": ["pipeline-bukhara-ural-1", "pipeline-bukhara-ural-2"],
    "p-china": ["pipeline-cagp-line-a", "pipeline-cagp-line-b", "pipeline-cagp-line-c"],
    "p-china-d": ["pipeline-cagp-line-d"],
    "p-gazli-kagan": ["pipeline-gazli-kagan", "pipeline-gazli-kagan-1-2", "pipeline-gazli-kagan-3", "pipeline-gazli-kagan-4"],
    "p-gazli-nukus": ["pipeline-gazli-nukus"],
    "p-bgr-tba": ["pipeline-bgr-tba-1", "pipeline-bgr-tba-2"],
    "p-mub-zir": ["pipeline-mubarek-zirabulak", "pipeline-mubarek-zirabulak-1", "pipeline-mubarek-zirabulak-2", "pipeline-mubarek-zirabulak-3"],
    "p-dbst": ["pipeline-jarkak-bukhara-samarkand-tashkent"],
    "p-mubarek-kagan": ["pipeline-mubarek-kagan", "pipeline-mubarek-kagan-1", "pipeline-mubarek-kagan-2", "pipeline-mubarek-gpp-ks0"],
    "p-sst": ["pipeline-shurtan-syrdarya", "pipeline-syrdarya-tashgres", "pipeline-paxtakor-yangiyer"],
    "p-kelif-mubarek": ["pipeline-kelif-mubarek"],
    "p-shurtan-sherabad": ["pipeline-shurtan-sherabad", "pipeline-shurtan-sherabad-2", "pipeline-termez-2"],
    "p-yangiyer-akhangaran": ["pipeline-yangiyer-ahangaran-1", "pipeline-yangiyer-ahangaran-2", "pipeline-ahangaran-almalyk"],
    "p-akhangaran-pungan": ["pipeline-ahangaran-pungan", "pipeline-ahangaran-pungan-loop"],
    "p-valley": ["pipeline-sokh-namangan", "pipeline-namangan-andijan", "pipeline-rishtan-bypass"],
    "p-osh": ["pipeline-khodjaabad-osh"],
    "p-tajik": ["pipeline-kelif-dushanbe", "pipeline-muzrabad-dushanbe"],
    "p-gazli-shymkent": ["pipeline-gazli-shymkent"],
    "p-akchalak-kungrad": [],
    "p-shakhpakhty": ["pipeline-shakhpakhty-karakalpakstan"],
    "p-urga": ["pipeline-tegirmon-samantepa"],
}

# Unique geolocated gas-map pipelines not present as separate corridors in gas-atlas
EXTRA_MAP_PIPELINES = [
    ("p-ursatyevskaya-fergana", "pipeline-ursatyevskaya-fergana", "exp", "operating"),
    ("p-ramitan-alat-karakul", "pipeline-ramitan-alat-karakul", "dom", "operating"),
]

COMPRESSOR_MAP: dict[str, list[str]] = {
    "cs-karakalpakiya": ["compressor-karakalpakiya"],
    "cs-akchalak": ["compressor-akchalak"],
    "cs-ks7": ["compressor-yuzhny-ustyurt"],
    "cs-kungrad": ["compressor-kungrad"],
    "cs-ks5": [],
    "cs-urgench": [],
    "cs-khiva": ["compressor-khiva"],
    "cs-gazli": ["compressor-gazli-bcs-6"],
    "cs-wkc2": ["compressor-atg-wkc2", "compressor-atg-gcs"],
    "cs-wkc1": [],
    "cs-ucs3": ["compressor-atg-ucs3"],
    "cs-wkc3": ["compressor-atg-wkc3"],
    "cs-kagan": [],
    "cs-mubarek": [],
    "cs-zirabulak": [],
    "cs-gallaaral": ["compressor-gallaorol-ks-3"],
    "cs-yangiyer": [],
    "cs-akhangaran": [],
    "cs-khodjaabad": ["compressor-khodjaabad-ugs-cs"],
}

BORDER_MAP: dict[str, str] = {
    "b-olot": "border-cagp-gedaim",
    "b-china-kz": "border-cagp-uzbekistan-kazakhstan",
    "b-karakalpakiya": "border-karakalpakiya",
    "b-bu-kz": "",
    "b-khiva": "border-cac-daryalik",
    "b-tashkent-kz": "border-kazakhstan-shymkent-corridor",
    "b-tajik": "border-tajikistan-south",
    "b-osh": "border-kyrgyzstan-osh",
}


def merge_datasets(atlas_dir: Path = DEFAULT_ATLAS_DIR, map_dir: Path = DEFAULT_MAP_DIR) -> dict[str, Any]:
    ga = _load_gas_atlas(atlas_dir)
    gm = _load_gas_map(map_dir)
    gm_by_id = {f["id"]: f for f in gm["features"]}
    ga_plants_by_id = {p["id"]: p for p in ga["plants"]}
    ga_power_by_id = {p["id"]: p for p in ga["power"]}
    ga_storage_by_id = {s["id"]: s for s in ga["storage"]}

    # 1. Deduplicate Gas Fields (38 canonical geolocated fields)
    fields_out = []
    merged_field_gm_ids: set[str] = set()
    for af in ga["fields"]:
        aid = af["id"]
        gm_ids = FIELD_MAP.get(aid, [])
        gm_feats = [gm_by_id[gid] for gid in gm_ids if gid in gm_by_id]
        merged_field_gm_ids.update(f["id"] for f in gm_feats)
        primary_gm = gm_feats[0] if gm_feats else None

        lon, lat, coord_src = _pick_coords(af["lon"], af["lat"], primary_gm)
        prod_bcm = float(af["prod"]) if af.get("prod") is not None else None
        depl = None
        for gf in gm_feats:
            df = _gm_first(gf, "depletion_pct")
            if df and isinstance(df.get("value"), (int, float)):
                depl = float(df["value"])
                break
        if depl is None:
            depl = _parse_depletion_from_text(_atlas_fact(af, "Depletion"))

        op = af.get("op") or "Uzbekneftegaz"
        reg = af.get("region") or "Uzbekistan"
        status = af.get("status") or "producing"
        py = af.get("py") or ""

        parts = [f"{op} · {reg}"]
        if prod_bcm is not None:
            yr_note = f" ({py})" if py else ""
            parts.append(f"{prod_bcm:g} bcm/yr{yr_note}")
        else:
            parts.append(status.capitalize())
        if depl is not None:
            parts.append(f"{depl:g}% depleted")
        elif status in ("mature", "depleted", "development", "exploration") and prod_bcm is not None:
            parts.append(status)

        rem = _first_sentence(_atlas_fact(af, "Remaining") or _atlas_fact(af, "Reserves"), 90)
        if rem:
            parts.append(f"Reserves: {rem}")
        if aid == "f-m25":
            parts.append("Co-located M-25 gas-chemical complex (5 bcm/yr planned)")

        fields_out.append({
            "id": aid,
            "name": html.unescape(af["name"]),
            "lon": lon,
            "lat": lat,
            "coord_source": coord_src,
            "status": status,
            "prod_bcm": round(prod_bcm, 3) if prod_bcm is not None else None,
            "depletion_pct": round(depl, 1) if depl is not None else None,
            "operator": op,
            "region": reg,
            "detail": " · ".join(parts),
            "merged_from": [aid] + [f["id"] for f in gm_feats],
        })

    # Verify EVERY geolocated field in gas-map was absorbed into a canonical field
    unmapped_gm_fields = [
        f["id"]
        for f in gm["features"]
        if f["layer"] == "field"
        and (f.get("geometry") or {}).get("coordinates")
        and f["id"] not in merged_field_gm_ids
    ]
    assert not unmapped_gm_fields, f"Unmapped geolocated gas-map fields: {unmapped_gm_fields}"

    # 2. Deduplicate Gas Power Plants (18 canonical stations)
    power_out = []
    for gm_id, spec in POWER_MAP.items():
        gf = gm_by_id[gm_id]
        coords = gf["geometry"]["coordinates"]
        lon, lat = round(float(coords[0]), 5), round(float(coords[1]), 5)
        merged_from = [gm_id]
        if spec["atlas_id"]:
            merged_from.append(spec["atlas_id"])
        power_out.append({
            "id": gm_id,
            "name": spec["name"],
            "lon": lon,
            "lat": lat,
            "mw": int(spec["mw"]),
            "status": spec["status"],
            "detail": spec["detail"],
            "merged_from": merged_from,
        })

    # 3. Deduplicate Gas Processing, GTL, Gas-Chemical & Fertilizer Plants (12 facilities)
    processing_out = []
    for aid, (gm_id, cap_bcm, cat) in PROCESSING_MAP.items():
        src_obj = ga_plants_by_id.get(aid) or ga_power_by_id[aid]
        gf = gm_by_id.get(gm_id) if gm_id else None
        lon, lat, coord_src = _pick_coords(src_obj["lon"], src_obj["lat"], gf)
        clean_name = _title_facility(src_obj["name"])
        if aid == "pw-ferganaazot":
            clean_name = "Farg'onaazot Ammonia & Urea Plant"
        elif aid == "pw-navoiyazot":
            clean_name = "Navoiyazot Ammonia & Urea Complex"
        elif aid == "pw-maxam":
            clean_name = "Maxam-Chirchiq Ammonia Plant"

        tag = html.unescape(src_obj.get("tag") or "")
        util_val = src_obj.get("util")
        util_txt = html.unescape(src_obj.get("utilTxt") or "")
        op_txt = _first_sentence(_atlas_fact(src_obj, "Operator") or _atlas_fact(src_obj, "Ownership"), 85)
        parts = [tag] if tag else []
        if util_val is not None:
            pct_str = f"{round(float(util_val) * 100)}% loaded"
            parts.append(f"{pct_str} ({util_txt})" if util_txt else pct_str)
        elif util_txt:
            parts.append(util_txt)
        if op_txt:
            parts.append(op_txt)
        if aid == "pw-maxam":
            parts.append("Court-ordered suspension Nov 2025")

        processing_out.append({
            "id": aid,
            "name": clean_name,
            "category": cat,
            "lon": lon,
            "lat": lat,
            "coord_source": coord_src,
            "cap_bcm": cap_bcm,
            "detail": " · ".join(parts),
            "merged_from": [aid] + ([gm_id] if gm_id else []),
        })

    # 4. Deduplicate Underground Gas Storage (4 UGS facilities)
    storage_out = []
    for aid, gm_id in STORAGE_MAP.items():
        s = ga_storage_by_id[aid]
        gf = gm_by_id.get(gm_id)
        lon, lat, coord_src = _pick_coords(s["lon"], s["lat"], gf)
        op_txt = _first_sentence(_atlas_fact(s, "Operator") or _atlas_fact(s, "Owner"), 85)
        parts = [html.unescape(s.get("tag") or "")]
        if s.get("fill") and s.get("fillLabel"):
            parts.append(f"Fill: {html.unescape(s['fillLabel'])}")
        if op_txt:
            parts.append(op_txt)
        storage_out.append({
            "id": aid,
            "name": _title_facility(s["name"]),
            "lon": lon,
            "lat": lat,
            "coord_source": coord_src,
            "working_bcm": float(s["work"]) if s.get("work") is not None else None,
            "detail": " · ".join(p for p in parts if p),
            "merged_from": [aid, gm_id],
        })

    # 5. Deduplicate Gas Pipelines (24 atlas corridors + 2 unique gas-map corridors = 26)
    pipelines_out = []
    for ap in ga["pipes"]:
        aid = ap["id"]
        gm_ids = [gid for gid in PIPELINE_MAP.get(aid, []) if gid in gm_by_id]
        pts = [[round(float(p[0]), 4), round(float(p[1]), 4)] for p in ap.get("pts", [])]
        op = _first_sentence(_atlas_fact(ap, "Operator"), 75)
        role = _first_sentence(_atlas_fact(ap, "Role") or _atlas_fact(ap, "Flow"), 90)
        detail_parts = []
        if ap.get("cap"):
            detail_parts.append(f"Design {ap['cap']:g} bcm/yr")
        if ap.get("flow"):
            fy = f" ({ap['flowYear']})" if ap.get("flowYear") else ""
            detail_parts.append(f"Flow {ap['flow']:g} bcm/yr{fy}")
        if ap.get("dia"):
            detail_parts.append(f"Ø {ap['dia']}")
        if op:
            detail_parts.append(op)
        if role:
            detail_parts.append(role)
        if len(gm_ids) > 1:
            detail_parts.append(f"Consolidated {len(gm_ids)} parallel strings")

        pipelines_out.append({
            "id": aid,
            "name": html.unescape(ap["name"]),
            "short": html.unescape(ap.get("short") or ap["name"]),
            "sys": ap.get("sys") or "dom",
            "status": ap.get("status") or "operating",
            "reversed": bool(ap.get("rev")),
            "cap_bcm": float(ap["cap"]) if ap.get("cap") is not None else None,
            "flow_bcm": float(ap["flow"]) if ap.get("flow") is not None else None,
            "flow_year": ap.get("flowYear"),
            "dia": ap.get("dia") or "",
            "pts": pts,
            "detail": " · ".join(detail_parts),
            "merged_from": [aid] + gm_ids,
        })

    for cid, gm_id, sys_code, status in EXTRA_MAP_PIPELINES:
        gf = gm_by_id[gm_id]
        coords = gf["geometry"]["coordinates"]
        pts = [[round(float(p[0]), 4), round(float(p[1]), 4)] for p in coords]
        name = gf["names"]["en"]
        length = _gm_first(gf, "length")
        dia = _gm_first(gf, "diameter")
        detail_parts = []
        if length:
            detail_parts.append(f"{length['value']} {length.get('unit', 'km')}")
        if dia:
            detail_parts.append(f"Ø {dia['value']} {dia.get('unit', 'mm')}")
        detail_parts.append("Uztransgaz regional trunk" if sys_code == "dom" else "Cross-border transit link via Sughd, TJ")
        pipelines_out.append({
            "id": cid,
            "name": name,
            "short": name.split("(")[0].strip(),
            "sys": sys_code,
            "status": status,
            "reversed": False,
            "cap_bcm": None,
            "flow_bcm": None,
            "flow_year": None,
            "dia": f"{dia['value']} mm" if dia else "",
            "pts": pts,
            "detail": " · ".join(detail_parts),
            "merged_from": [gm_id],
        })

    # 6. Deduplicate Compressor Stations (19 canonical stations)
    compressors_out = []
    for cs in ga["stations"]:
        aid = cs["id"]
        gm_ids = [gid for gid in COMPRESSOR_MAP.get(aid, []) if gid in gm_by_id]
        primary_gm = gm_by_id[gm_ids[0]] if gm_ids else None
        lon, lat, coord_src = _pick_coords(cs["lon"], cs["lat"], primary_gm)
        op = _first_sentence(_atlas_fact(cs, "Operator"), 75) or "Uztransgaz"
        units = _first_sentence(_atlas_fact(cs, "Units"), 95)
        parts = [html.unescape(cs.get("tag") or ""), f"Operator: {op}"]
        if cs.get("val"):
            parts.append(html.unescape(cs["val"]))
        if units:
            parts.append(units)
        compressors_out.append({
            "id": aid,
            "name": html.unescape(cs["name"]),
            "lon": lon,
            "lat": lat,
            "coord_source": coord_src,
            "operator": op,
            "tag": html.unescape(cs.get("tag") or ""),
            "val": html.unescape(cs.get("val") or ""),
            "detail": " · ".join(p for p in parts if p),
            "merged_from": [aid] + gm_ids,
        })

    # 7. Deduplicate Cross-Border Metering Points (8 canonical crossings)
    borders_out = []
    for b in ga["borders"]:
        aid = b["id"]
        gm_id = BORDER_MAP.get(aid) or ""
        gf = gm_by_id.get(gm_id) if gm_id else None
        lon, lat, coord_src = _pick_coords(b["lon"], b["lat"], gf)
        parts = [b.get("tag") or ""]
        if b.get("val"):
            parts.append(b["val"])
        borders_out.append({
            "id": aid,
            "name": b["name"],
            "short": b.get("short") or b["name"],
            "lon": lon,
            "lat": lat,
            "coord_source": coord_src,
            "val": b.get("val") or "",
            "detail": " · ".join(p for p in parts if p),
            "merged_from": [aid] + ([gm_id] if gf else []),
        })

    # Deduplication audit metadata
    audit = {
        "as_of": "2026-11",
        "upstream_repos": [
            "https://github.com/sardoru/uzbekistan-gas-map",
            "https://github.com/sardoru/uzbekistan-gas-atlas",
        ],
        "counts": {
            "gas_fields": len(fields_out),
            "gas_power_plants": len(power_out),
            "gas_processing_and_fertilizer": len(processing_out),
            "underground_gas_storage": len(storage_out),
            "pipelines": len(pipelines_out),
            "compressor_stations": len(compressors_out),
            "border_crossings": len(borders_out),
        },
        "dedup_notes": {
            "fields": f"Merged 38 geolocated gas-atlas fields with {len(merged_field_gm_ids)} matching gas-map records (100% of geolocated gas-map fields matched); replaces 3 coarse UZ gas buckets in CentralAsiaCiv.",
            "power_plants": f"Merged 18 individual GEM/surveyed gas power stations from gas-map with 10 hub profiles from gas-atlas; supersedes {len(SUPERSEDED_WRI_UZ_PLANTS)} outdated 2018 WRI UZ thermal stations and 2 legacy EXTRA_RESOURCES entries.",
            "processing_and_fertilizer": "Merged 9 gas-atlas processing/GTL/GCC plants + 3 fertilizer complexes with 11 matching gas-map plant records; M-25 GCC consolidated onto M-25 field (same Boysun site).",
            "storage": "Exact 4-for-4 deduplication of Gazli, Khodjaabad, Northern Sokh, and Korabayir/Qorabayir UGS.",
            "pipelines": "Consolidated 54 gas-map individual pipeline strings + 24 gas-atlas corridors into 26 canonical non-overlapping corridors.",
            "compressors": "Merged 19 gas-atlas trunk compressor stations with 12 geolocated gas-map compressor records (East Berdakh field booster folded into East Berdakh field).",
            "borders": "Exact 8-for-8 deduplication of cross-border gas metering points.",
        },
        "superseded_wri_uz_plants": SUPERSEDED_WRI_UZ_PLANTS,
    }

    doc = {
        "audit": audit,
        "national_summary": {
            "as_of": ga.get("asof"),
            "kpi": ga.get("kpi", []),
            "balance": ga.get("balance", []),
        },
        "fields": fields_out,
        "power_plants": power_out,
        "processing_plants": processing_out,
        "storage": storage_out,
        "pipelines": pipelines_out,
        "compressors": compressors_out,
        "borders": borders_out,
    }

    # Final uniqueness assertions
    for section in ("fields", "power_plants", "processing_plants", "storage", "pipelines", "compressors", "borders"):
        ids = [x["id"] for x in doc[section]]
        names = [x["name"].lower() for x in doc[section]]
        assert len(ids) == len(set(ids)), f"Duplicate IDs in {section}"
        assert len(names) == len(set(names)), f"Duplicate names in {section}"

    return doc


def main() -> None:
    doc = merge_datasets()
    OUT_PATH.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {OUT_PATH} ({OUT_PATH.stat().st_size:,} bytes)")
    for k, v in doc["audit"]["counts"].items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
