#!/usr/bin/env python3
"""Google Map Pack scanner.

Scant een geo-grid rond een middelpunt en bepaalt per rasterpunt op welke
positie een bedrijf staat in de lokale Google-resultaten (Places API Text
Search). Positie 1-3 = de "map pack". Legt per meetpunt de volledige top 20
vast (incl. categorieën en websites) en voert optioneel een website-audit uit
op de topconcurrenten: robots.txt, sitemap.xml, paginatitels, structured data,
llms.txt en de dekking van hun GMB-categorieën op hun site.

Output: CSV's (metingen + concurrenten + audit) en een HTML-rapport met de
meetpunten op een interactieve kaart (GMB-locatie centraal met een speld),
concurrentie-analyse en positie-indicatoren per concurrent.

Gebruik:
    python mappack_scanner.py --business "Bakkerij Jansen" \
        --keyword "bakker" --keyword "vers brood" \
        --lat 52.3702 --lng 4.8952 --radius-km 2 --grid 10

Vereist een Google Maps API key (Places API "New" ingeschakeld) via
--api-key of de omgevingsvariabele GOOGLE_MAPS_API_KEY (.env wordt gelezen).
Probeer zonder key eerst: python mappack_scanner.py --demo
"""

import argparse
import csv
import html
import json
import math
import os
import random
import re
import sys
import time
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlparse

import requests

from site_audit import SD_CHECKLIST, SiteAudit, audit_site

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

PLACES_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
PLACES_DETAILS_URL = "https://places.googleapis.com/v1/places/{place_id}"

# Volledige veldenset: categorieën, website en locatie erbij (duurdere SKU).
FIELD_MASK_FULL = ",".join([
    "places.id", "places.displayName", "places.formattedAddress",
    "places.rating", "places.userRatingCount",
    "places.location", "places.types", "places.primaryTypeDisplayName",
    "places.websiteUri",
])
# Goedkopere set voor --light: geen audit/categorieën mogelijk.
FIELD_MASK_LIGHT = ",".join([
    "places.id", "places.displayName", "places.formattedAddress",
    "places.rating", "places.userRatingCount",
])
MAX_RESULTS = 20  # pageSize-limiet van de Places API
MAP_PACK_SIZE = 3

# Generieke Places-types die geen "dienst" beschrijven.
GENERIC_TYPES = {
    "point_of_interest", "establishment", "food", "store", "health",
    "finance", "place_of_worship", "premise", "geocode",
}


@dataclass
class GridPoint:
    row: int
    col: int
    lat: float
    lng: float


@dataclass
class ScanResult:
    keyword: str
    point: GridPoint
    rank: int | None  # None = niet gevonden in de top 20
    listings: list[dict] = field(default_factory=list)  # volledige top 20, op volgorde
    matched_name: str | None = None

    @property
    def in_map_pack(self) -> bool:
        return self.rank is not None and self.rank <= MAP_PACK_SIZE

    @property
    def top3(self) -> list[str]:
        return [l["name"] for l in self.listings[:MAP_PACK_SIZE]]


def build_grid(lat: float, lng: float, radius_km: float, size: int) -> list[GridPoint]:
    """Vierkant raster van size x size punten, gecentreerd op (lat, lng)."""
    km_per_deg_lat = 111.32
    km_per_deg_lng = 111.32 * math.cos(math.radians(lat))
    step_km = (2 * radius_km) / (size - 1) if size > 1 else 0.0
    offset = (size - 1) / 2
    points = []
    for row in range(size):
        for col in range(size):
            d_north = (offset - row) * step_km
            d_east = (col - offset) * step_km
            points.append(
                GridPoint(
                    row=row,
                    col=col,
                    lat=lat + d_north / km_per_deg_lat,
                    lng=lng + d_east / km_per_deg_lng,
                )
            )
    return points


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def normalize(name: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", name.casefold()).strip()


def tokens(text: str) -> set[str]:
    return {t for t in normalize(text.replace("_", " ")).split() if len(t) > 3}


def is_match(target: str, candidate: str, place_id: str | None, candidate_id: str) -> bool:
    if place_id:
        return candidate_id == place_id
    a, b = normalize(target), normalize(candidate)
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.8


def place_services(types: list[str]) -> list[str]:
    return [t.replace("_", " ") for t in types if t not in GENERIC_TYPES]


def fetch_place_details(api_key: str, place_id: str) -> dict:
    resp = requests.get(
        PLACES_DETAILS_URL.format(place_id=place_id),
        headers={"X-Goog-Api-Key": api_key,
                 "X-Goog-FieldMask": "location,displayName"},
        timeout=30)
    if resp.status_code != 200:
        raise RuntimeError(f"Place Details-fout {resp.status_code}: {resp.text[:300]}")
    return resp.json()


def search_places(api_key: str, keyword: str, point: GridPoint, radius_m: float,
                  language: str, region: str, field_mask: str) -> list[dict]:
    body = {
        "textQuery": keyword,
        "pageSize": MAX_RESULTS,
        "languageCode": language,
        "regionCode": region,
        "locationBias": {
            "circle": {
                "center": {"latitude": point.lat, "longitude": point.lng},
                "radius": radius_m,
            }
        },
    }
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": field_mask,
    }
    for attempt in range(3):
        resp = requests.post(PLACES_SEARCH_URL, json=body, headers=headers, timeout=30)
        if resp.status_code == 429:
            time.sleep(2 ** (attempt + 1))
            continue
        if resp.status_code != 200:
            raise RuntimeError(
                f"Places API-fout {resp.status_code} voor '{keyword}': {resp.text[:300]}"
            )
        return resp.json().get("places", [])
    raise RuntimeError("Places API blijft rate-limiten (HTTP 429); probeer het later opnieuw.")


def scan_point(api_key: str, business: str, place_id: str | None, keyword: str,
               point: GridPoint, radius_m: float, language: str, region: str,
               field_mask: str) -> ScanResult:
    places = search_places(api_key, keyword, point, radius_m, language, region, field_mask)
    listings = []
    rank = None
    matched = None
    for i, place in enumerate(places, start=1):
        name = place.get("displayName", {}).get("text", "")
        loc = place.get("location") or {}
        listings.append({
            "id": place.get("id", ""),
            "name": name,
            "rating": place.get("rating"),
            "reviews": place.get("userRatingCount"),
            "website": place.get("websiteUri"),
            "types": place.get("types") or [],
            "primary": (place.get("primaryTypeDisplayName") or {}).get("text"),
            "lat": loc.get("latitude"),
            "lng": loc.get("longitude"),
        })
        if rank is None and is_match(business, name, place_id, place.get("id", "")):
            rank = i
            matched = name
    return ScanResult(keyword=keyword, point=point, rank=rank,
                      listings=listings, matched_name=matched)


# ---------------------------------------------------------------------------
# Demo-modus
# ---------------------------------------------------------------------------

DEMO_COMPETITORS = [
    "Concurrent De Groot", "Lokaal & Zo", "Van Dijk B.V.", "Buurtbedrijf Noord",
    "Firma Willemsen", "De Gouden Korenaar", "Broodhuys Centrum", "Meesters & Zonen",
    "'t Hoekje", "Ambacht aan de Gracht", "Nieuwmarkt Speciaal", "De Kleine Winst",
]


def _demo_types(keyword: str, crng: random.Random) -> list[str]:
    main = normalize(keyword).split()[0] if normalize(keyword) else "dienst"
    extra = crng.sample(["catering", "webshop", "workshops", "bezorging", "specialiteiten"], 2)
    return [main] + extra


def demo_scan(business: str, keyword: str, grid: list[GridPoint], size: int,
              center: tuple[float, float]) -> list[ScanResult]:
    """Nepdata: rank wordt slechter naarmate je verder van het midden zit."""
    rng = random.Random(hash((business, keyword)) & 0xFFFF)
    comps = []
    for name in DEMO_COMPETITORS:
        crng = random.Random(hash((keyword, name)) & 0xFFFF)
        slug = normalize(name).replace(" ", "")
        comps.append({
            "id": "demo-" + slug,
            "name": name,
            "strength": crng.uniform(1.0, 9.0),
            "rating": round(crng.uniform(3.4, 4.9), 1),
            "reviews": crng.randint(15, 900),
            "website": f"https://www.{slug}.nl",
            "types": _demo_types(keyword, crng),
            "primary": keyword.split()[0].capitalize(),
            "lat": center[0] + crng.uniform(-0.015, 0.015),
            "lng": center[1] + crng.uniform(-0.02, 0.02),
        })
    target_slug = normalize(business).replace(" ", "")
    target = {
        "id": "demo-doelbedrijf",
        "name": business,
        "rating": round(rng.uniform(4.0, 4.9), 1),
        "reviews": rng.randint(40, 600),
        "website": f"https://www.{target_slug}.nl",
        "types": _demo_types(keyword, rng),
        "primary": keyword.split()[0].capitalize(),
        "lat": center[0],
        "lng": center[1],
    }
    half = (size - 1) / 2
    results = []
    for p in grid:
        dist = math.hypot(p.row - half, p.col - half)
        target_score = 9.5 - dist * (4.0 / max(half, 1)) + rng.uniform(-1.5, 1.5)
        scored = [(c["strength"] + rng.uniform(-1.2, 1.2), c) for c in comps]
        if target_score > 0.5:
            scored.append((target_score, target))
        scored.sort(key=lambda t: -t[0])
        listings = [{k: c[k] for k in ("id", "name", "rating", "reviews", "website",
                                       "types", "primary", "lat", "lng")}
                    for _, c in scored[:MAX_RESULTS]]
        rank = next((i for i, l in enumerate(listings, 1) if l["id"] == target["id"]), None)
        results.append(ScanResult(keyword=keyword, point=p, rank=rank, listings=listings,
                                  matched_name=business if rank else None))
    return results


def demo_audit(name: str, website: str, services: list[str]) -> SiteAudit:
    rng = random.Random(hash(("audit", website)) & 0xFFFF)
    audit = SiteAudit(website=website)
    audit.reachable = True
    audit.robots_present = rng.random() < 0.85
    audit.robots_sitemaps = [website + "/sitemap.xml"] if audit.robots_present else []
    audit.sitemap_present = rng.random() < 0.8
    audit.sitemap_url_count = rng.randint(8, 320) if audit.sitemap_present else 0
    audit.llms_txt = rng.random() < 0.12
    audit.page_titles = [(website, f"{name} | Officiële website")] + [
        (f"{website}/{normalize(s).replace(' ', '-')}", f"{s.capitalize()} - {name}")
        for s in services[:3] if rng.random() < 0.7
    ]
    probabilities = {"local_business": 0.55, "address": 0.6, "geo": 0.35,
                     "opening_hours": 0.45, "aggregate_rating": 0.3,
                     "services": 0.25, "organization": 0.5, "breadcrumb": 0.4}
    audit.sd_checks = {key: rng.random() < p for key, p in probabilities.items()}
    if audit.sd_checks["local_business"]:
        audit.sd_types = ["LocalBusiness", "PostalAddress"]
    audit.services_covered = [
        (s, rng.random() < 0.6, rng.choice(["paginatitel", "URL in sitemap"]))
        for s in services
    ]
    return audit


# ---------------------------------------------------------------------------
# Aggregatie
# ---------------------------------------------------------------------------

def aggregate_competitors(results: list[ScanResult], business: str,
                          place_id: str | None,
                          center: tuple[float, float]) -> list[dict]:
    """Statistieken per bedrijf over alle meetpunten van één zoekwoord."""
    n_points = len(results)
    agg: dict[str, dict] = {}
    for r in results:
        for i, l in enumerate(r.listings, start=1):
            key = l["id"] or normalize(l["name"])
            rec = agg.setdefault(key, {
                "name": l["name"], "ranks": [], "pack": 0,
                "rating": l.get("rating"), "reviews": l.get("reviews"),
                "website": l.get("website"), "types": l.get("types") or [],
                "primary": l.get("primary"),
                "lat": l.get("lat"), "lng": l.get("lng"),
                "is_target": is_match(business, l["name"], place_id, l["id"]),
            })
            rec["ranks"].append(i)
            if i <= MAP_PACK_SIZE:
                rec["pack"] += 1
    rows = []
    for rec in agg.values():
        distance = None
        if rec["lat"] is not None and rec["lng"] is not None:
            distance = haversine_km(center[0], center[1], rec["lat"], rec["lng"])
        rows.append({
            "name": rec["name"],
            "avg_rank": sum(rec["ranks"]) / len(rec["ranks"]),
            "best_rank": min(rec["ranks"]),
            "pack_pct": 100 * rec["pack"] / n_points,
            "cover_pct": 100 * len(rec["ranks"]) / n_points,
            "rating": rec["rating"],
            "reviews": rec["reviews"],
            "website": rec["website"],
            "types": rec["types"],
            "primary": rec["primary"],
            "distance_km": distance,
            "is_target": rec["is_target"],
        })
    rows.sort(key=lambda r: (-r["pack_pct"], r["avg_rank"]))
    for i, row in enumerate(rows, start=1):
        row["pos"] = i
    return rows


# ---------------------------------------------------------------------------
# CSV-output
# ---------------------------------------------------------------------------

def write_csv(results: list[ScanResult], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["keyword", "rij", "kolom", "lat", "lng", "positie",
                         "in_map_pack", "gevonden_als", "top3"])
        for r in results:
            writer.writerow([
                r.keyword, r.point.row, r.point.col,
                f"{r.point.lat:.6f}", f"{r.point.lng:.6f}",
                r.rank if r.rank is not None else "",
                "ja" if r.in_map_pack else "nee",
                r.matched_name or "",
                " | ".join(r.top3),
            ])


def write_competitor_csv(by_keyword: dict[str, list[dict]], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["keyword", "rang", "bedrijf", "categorie", "in_map_pack_pct",
                         "gem_positie", "beste_positie", "dekking_top20_pct",
                         "beoordeling", "reviews", "afstand_km", "website",
                         "is_doelbedrijf"])
        for keyword, rows in by_keyword.items():
            for row in rows:
                writer.writerow([
                    keyword, row["pos"], row["name"], row["primary"] or "",
                    f"{row['pack_pct']:.0f}", f"{row['avg_rank']:.1f}",
                    row["best_rank"], f"{row['cover_pct']:.0f}",
                    row["rating"] if row["rating"] is not None else "",
                    row["reviews"] if row["reviews"] is not None else "",
                    f"{row['distance_km']:.2f}" if row["distance_km"] is not None else "",
                    row["website"] or "",
                    "ja" if row["is_target"] else "nee",
                ])


def write_audit_csv(audits: dict[str, tuple[str, SiteAudit]], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["bedrijf", "website", "bereikbaar", "robots_txt",
                         "robots_blokkeert_alles", "sitemap", "sitemap_urls",
                         "llms_txt", "sd_score", "sd_max"]
                        + [f"sd_{key}" for key, _ in SD_CHECKLIST]
                        + ["dienstendekking_pct", "diensten_gedekt",
                           "diensten_totaal", "fout"])
        for name, audit in audits.values():
            covered = sum(1 for _, ok, _ in audit.services_covered if ok)
            writer.writerow([
                name, audit.website, "ja" if audit.reachable else "nee",
                "ja" if audit.robots_present else "nee",
                "ja" if audit.robots_blocks_all else "nee",
                "ja" if audit.sitemap_present else "nee",
                audit.sitemap_url_count,
                "ja" if audit.llms_txt else "nee",
                audit.sd_score, audit.sd_max]
                + [("ja" if audit.sd_checks.get(key) else "nee") for key, _ in SD_CHECKLIST]
                + [f"{audit.coverage_pct:.0f}" if audit.coverage_pct is not None else "",
                   covered, len(audit.services_covered), audit.error])


# ---------------------------------------------------------------------------
# HTML-rapport
# ---------------------------------------------------------------------------

# Sequentiële blauwe ramp (gevalideerd): index 0 = beste positie. De markers
# liggen op de (lichte) kaartondergrond, dus beide thema's gebruiken deze ramp.
RAMP = ["#0d366b", "#104281", "#184f95", "#1c5cab", "#256abf", "#2a78d6",
        "#3987e5", "#5598e7", "#6da7ec", "#86b6ef", "#9ec5f4", "#b7d3f6", "#cde2fb"]


def ramp_index(rank: int) -> int:
    """Positie 1..20 -> ramp-index 0..12 (1 = meest verzadigd)."""
    if rank <= 10:
        return rank - 1
    if rank <= 15:
        return 10 + (rank - 11) // 3
    return 12


def nl_num(value: float, decimals: int = 1) -> str:
    return f"{value:.{decimals}f}".replace(".", ",")


REPORT_TEMPLATE = """<!doctype html>
<html lang="nl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
  :root {
    --surface: #fcfcfb; --page: #f9f9f7; --ink: #0b0b0b; --ink-2: #52514e;
    --muted: #898781; --hairline: #e1e0d9; --nf-bg: #f0efec;
    --border: rgba(11,11,11,0.10); --accent: #2a78d6;
    --target-wash: rgba(42,120,214,0.08);
    --ok: #006300; --bad: #d03b3b;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --surface: #1a1a19; --page: #0d0d0d; --ink: #ffffff; --ink-2: #c3c2b7;
      --muted: #898781; --hairline: #2c2c2a; --nf-bg: #383835;
      --border: rgba(255,255,255,0.10); --accent: #3987e5;
      --target-wash: rgba(57,135,229,0.14);
      --ok: #0ca30c; --bad: #e66767;
    }
  }
  * { box-sizing: border-box; margin: 0; }
  body {
    font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
    background: var(--page); color: var(--ink); padding: 2rem 1rem;
  }
  main { max-width: 68rem; margin: 0 auto; }
  h1 { font-size: 1.4rem; }
  h2 { font-size: 1.1rem; margin: 0 0 .75rem; }
  h3 { font-size: .95rem; margin: 1.25rem 0 .5rem; }
  .sub { color: var(--ink-2); margin: .35rem 0 1.5rem; font-size: .9rem; }
  .note { color: var(--ink-2); font-size: .85rem; margin-bottom: 1rem; }
  .kw {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 10px; padding: 1.25rem; margin-bottom: 1.5rem;
  }
  .tiles { display: flex; gap: 2rem; flex-wrap: wrap; margin-bottom: 1rem; }
  .tile-v { font-size: 1.6rem; font-weight: 650; display: block; }
  .tile-l { color: var(--ink-2); font-size: .8rem; }
  .map { height: 460px; border-radius: 8px; border: 1px solid var(--border); }
  .map-fallback { padding: .75rem; color: var(--ink-2); font-size: .85rem; }
  .fallback-grid { display: grid; gap: 2px; max-width: 26rem; margin-top: .5rem; }
  .fallback-grid .cell { aspect-ratio: 1; display: flex; align-items: center;
    justify-content: center; border-radius: 3px; font-weight: 600; font-size: .78rem; }
  .legend { display: flex; align-items: center; gap: .5rem; color: var(--ink-2);
            font-size: .8rem; margin-top: .6rem; flex-wrap: wrap; }
  .legend .swatches { display: flex; }
  .legend .swatches span { width: 14px; height: 14px; display: inline-block; }
  .pt-wrap, .pin-wrap { background: none; border: none; }
  .pt {
    width: 30px; height: 30px; border-radius: 50%;
    display: flex; align-items: center; justify-content: center;
    font-weight: 650; font-size: .78rem; border: 2px solid #ffffff;
    box-shadow: 0 1px 4px rgba(0,0,0,.35);
    font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
  }
  .pt.nf { background: #f0efec; color: #898781; border-style: dashed; border-color: #898781; }
  @media (prefers-color-scheme: dark) {
    .leaflet-tile { filter: brightness(.6) invert(1) contrast(3)
                    hue-rotate(200deg) saturate(.3) brightness(.7); }
    .leaflet-container { background: #1a1a19; }
    .leaflet-control-attribution { background: rgba(26,26,25,.8); color: #898781; }
    .leaflet-control-attribution a { color: #c3c2b7; }
  }
  .tblwrap { overflow-x: auto; }
  table { border-collapse: collapse; width: 100%; font-size: .84rem; }
  th, td { text-align: left; padding: .42rem .6rem; border-bottom: 1px solid var(--hairline);
           white-space: nowrap; }
  td.wide { white-space: normal; }
  th { color: var(--ink-2); font-weight: 600; }
  td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
  tr.target { background: var(--target-wash); font-weight: 600; }
  .you { display: inline-block; margin-left: .45rem; padding: .05rem .45rem;
         border-radius: 99px; background: var(--accent); color: #fff;
         font-size: .68rem; font-weight: 650; vertical-align: 1px; }
  .cat { color: var(--ink-2); }
  .bar-cell { min-width: 10rem; }
  .bar-track { position: relative; background: var(--nf-bg); border-radius: 3px;
               height: 14px; overflow: hidden; }
  .bar-fill { position: absolute; inset: 0 auto 0 0; background: var(--accent);
              border-radius: 3px; }
  .bar-cell .pct { margin-left: .5rem; font-variant-numeric: tabular-nums; }
  .bar-row { display: flex; align-items: center; }
  .bar-row .bar-track { flex: 1; }
  details { margin-top: 1rem; }
  summary { cursor: pointer; color: var(--ink-2); }
  details.audit {
    margin-top: .5rem; border: 1px solid var(--hairline); border-radius: 8px;
    padding: .55rem .8rem; background: var(--surface);
  }
  details.audit summary { color: var(--ink); font-size: .86rem; }
  details.audit summary .meta { color: var(--ink-2); font-weight: 400; }
  details.audit.target { background: var(--target-wash); }
  .factors { margin-top: .6rem; }
  .factors td:first-child { color: var(--ink-2); width: 16rem; }
  .st { font-weight: 650; }
  .st.ok { color: var(--ok); }
  .st.bad { color: var(--bad); }
  .st.info { color: var(--muted); }
  .titles { margin: .5rem 0 0 1.1rem; padding: 0; font-size: .8rem; color: var(--ink-2); }
  .titles li { margin-bottom: .15rem; }
  .pop b { font-size: .85rem; }
  .pop ol { margin: .3rem 0 0 1.1rem; padding: 0; }
</style>
</head>
<body>
<main>
  <h1>__TITLE__</h1>
  <p class="sub">__SUBTITLE__</p>
  __DEMO_NOTE__
  __SECTIONS__
</main>
<script>
const payload = __PAYLOAD__;
const ramp = __RAMP__;

function esc(s) {
  return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function markerHtml(p) {
  const cls = "pt" + (p.rank === null ? " nf" : "");
  const style = p.rank === null ? "" :
    `background:${ramp[p.rampIdx]};color:${p.rampIdx <= 5 ? "#ffffff" : "#0b0b0b"}`;
  return `<div class="${cls}" style="${style}">${p.rank === null ? "\\u2013" : p.rank}</div>`;
}

function popupHtml(kw, p) {
  const pos = p.rank === null ? "Niet gevonden in top 20" : `Positie ${p.rank}`;
  const top3 = p.top3.map(n => `<li>${esc(n)}</li>`).join("");
  return `<div class="pop"><b>${pos}</b><br>` +
         `<small>${p.lat.toFixed(4)}, ${p.lng.toFixed(4)}</small>` +
         `<br><small>Map pack hier:</small><ol>${top3}</ol></div>`;
}

const PIN_SVG = `<svg width="34" height="46" viewBox="0 0 34 46" xmlns="http://www.w3.org/2000/svg">
  <path d="M17 45C17 45 31 26 31 15A14 14 0 1 0 3 15C3 26 17 45 17 45Z"
        fill="#d03b3b" stroke="#ffffff" stroke-width="2.5"/>
  <circle cx="17" cy="15" r="5" fill="#ffffff"/></svg>`;

function fallbackGrid(container, kw, size) {
  container.classList.remove("map");
  container.innerHTML =
    '<div class="map-fallback">Kaart kon niet laden (internetverbinding nodig voor ' +
    'kaarttegels). Schematische weergave:</div>';
  const grid = document.createElement("div");
  grid.className = "fallback-grid";
  grid.style.gridTemplateColumns = `repeat(${size}, 1fr)`;
  kw.points.forEach(p => {
    const cell = document.createElement("div");
    cell.className = "cell";
    if (p.rank === null) {
      cell.style.background = "var(--nf-bg)"; cell.style.color = "var(--muted)";
      cell.textContent = "\\u2013";
    } else {
      cell.style.background = ramp[p.rampIdx];
      cell.style.color = p.rampIdx <= 5 ? "#ffffff" : "#0b0b0b";
      cell.textContent = p.rank;
    }
    cell.title = p.rank === null ? "Niet gevonden in top 20" : `Positie ${p.rank}`;
    grid.appendChild(cell);
  });
  container.querySelector(".map-fallback").appendChild(grid);
}

payload.keywords.forEach((kw, i) => {
  const el = document.getElementById("map-" + i);
  if (typeof L === "undefined") { fallbackGrid(el, kw, payload.grid); return; }
  const map = L.map(el, { scrollWheelZoom: false });
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
  }).addTo(map);
  const bounds = [];
  kw.points.forEach(p => {
    bounds.push([p.lat, p.lng]);
    const icon = L.divIcon({ html: markerHtml(p), className: "pt-wrap",
                             iconSize: [30, 30], iconAnchor: [15, 15] });
    L.marker([p.lat, p.lng], { icon }).addTo(map).bindPopup(popupHtml(kw, p));
  });
  const c = payload.center;
  const pinIcon = L.divIcon({ html: PIN_SVG, className: "pin-wrap",
                              iconSize: [34, 46], iconAnchor: [17, 44] });
  L.marker([c.lat, c.lng], { icon: pinIcon, zIndexOffset: 1000 }).addTo(map)
    .bindPopup(`<div class="pop"><b>${esc(c.name)}</b><br>` +
               `<small>Jouw vestiging (GMB-locatie)</small></div>`);
  map.fitBounds(bounds, { padding: [40, 40] });
  map.setView([c.lat, c.lng], map.getZoom());
});

document.querySelectorAll(".legend .swatches").forEach(el => {
  el.innerHTML = ramp.map(c => `<span style="background:${c}"></span>`).join("");
});
</script>
</body>
</html>
"""


def _st(ok: bool | None, ok_text: str, bad_text: str, info_text: str = "") -> str:
    if ok is None:
        return f'<span class="st info">&#9675; {info_text}</span>'
    if ok:
        return f'<span class="st ok">&#10003; {ok_text}</span>'
    return f'<span class="st bad">&#10007; {bad_text}</span>'


def competitor_table_html(rows: list[dict], max_rows: int = 10) -> str:
    shown = rows[:max_rows]
    target = next((r for r in rows if r["is_target"]), None)
    if target and target not in shown:
        shown = shown + [target]
    body = []
    for r in shown:
        name = html.escape(r["name"])
        you = '<span class="you">jij</span>' if r["is_target"] else ""
        category = html.escape(r["primary"]) if r["primary"] else "–"
        rating = nl_num(r["rating"]) if r["rating"] is not None else "–"
        reviews = f"{r['reviews']:,}".replace(",", ".") if r["reviews"] is not None else "–"
        distance = nl_num(r["distance_km"]) if r["distance_km"] is not None else "–"
        cls = ' class="target"' if r["is_target"] else ""
        body.append(
            f"<tr{cls}><td class='num'>{r['pos']}</td>"
            f"<td class='wide'>{name}{you}</td>"
            f"<td class='cat'>{category}</td>"
            f"<td class='bar-cell'><div class='bar-row'><div class='bar-track'>"
            f"<div class='bar-fill' style='width:{r['pack_pct']:.0f}%'></div></div>"
            f"<span class='pct'>{r['pack_pct']:.0f}%</span></div></td>"
            f"<td class='num'>{nl_num(r['avg_rank'])}</td>"
            f"<td class='num'>{r['best_rank']}</td>"
            f"<td class='num'>{distance}</td>"
            f"<td class='num'>{rating}</td>"
            f"<td class='num'>{reviews}</td></tr>"
        )
    return f"""
      <h3>Concurrentie in de map pack</h3>
      <div class="tblwrap">
      <table>
        <thead><tr><th class="num">#</th><th>Bedrijf</th><th>Categorie</th>
          <th>In map pack</th><th class="num">Gem. positie</th><th class="num">Beste</th>
          <th class="num">Afstand (km)</th><th class="num">Beoordeling</th>
          <th class="num">Reviews</th></tr></thead>
        <tbody>{''.join(body)}</tbody>
      </table>
      </div>"""


def audit_card_html(keyword: str, row: dict, audit: SiteAudit | None,
                    avg_rating: float | None, avg_reviews: float | None) -> str:
    name = html.escape(row["name"])
    you = '<span class="you">jij</span>' if row["is_target"] else ""
    cls = "audit target" if row["is_target"] else "audit"

    factors: list[tuple[str, str]] = []
    if row["distance_km"] is not None:
        factors.append(("Afstand tot jouw locatie",
                        _st(None, "", "", f"{nl_num(row['distance_km'])} km "
                            "(dichterbij het zoekpunt = voordeel)")))
    kw_tokens = tokens(keyword)
    factors.append(("Zoekwoord in bedrijfsnaam",
                    _st(bool(kw_tokens & tokens(row["name"])),
                        "naam bevat het zoekwoord (bewezen ranking-voordeel)",
                        "geen zoekwoord in de naam")))
    cat_tokens = tokens(" ".join(row["types"])) | tokens(row["primary"] or "")
    factors.append(("Categorie sluit aan op zoekwoord",
                    _st(bool(kw_tokens & cat_tokens) if cat_tokens else None,
                        "GMB-categorie matcht het zoekwoord",
                        "categorie matcht het zoekwoord niet",
                        "categorie onbekend")))
    if row["rating"] is not None and avg_rating:
        factors.append(("Beoordeling",
                        _st(row["rating"] >= avg_rating,
                            f"{nl_num(row['rating'])} (boven het gemiddelde van "
                            f"{nl_num(avg_rating)})",
                            f"{nl_num(row['rating'])} (onder het gemiddelde van "
                            f"{nl_num(avg_rating)})")))
    if row["reviews"] is not None and avg_reviews:
        factors.append(("Aantal reviews",
                        _st(row["reviews"] >= avg_reviews,
                            f"{row['reviews']} (boven het gemiddelde van {avg_reviews:.0f})",
                            f"{row['reviews']} (onder het gemiddelde van {avg_reviews:.0f})")))

    if not row["website"]:
        factors.append(("Website", _st(False, "", "geen website gekoppeld aan het "
                                                  "profiel (groot nadeel)")))
        summary_meta = "geen website"
        extra = ""
    elif audit is None:
        factors.append(("Website", _st(None, "", "", "niet geauditeerd")))
        summary_meta = urlparse(row["website"]).netloc or row["website"]
        extra = ""
    elif not audit.reachable:
        factors.append(("Website", _st(False, "", f"niet bereikbaar ({audit.error})")))
        summary_meta = urlparse(row["website"]).netloc or row["website"]
        extra = ""
    else:
        domain = urlparse(audit.website if "//" in audit.website
                          else "https://" + audit.website).netloc or audit.website
        robots_extra = " (blokkeert alles!)" if audit.robots_blocks_all else ""
        factors.append(("robots.txt",
                        _st(audit.robots_present and not audit.robots_blocks_all,
                            "aanwezig" + (" en verwijst naar sitemap"
                                          if audit.robots_sitemaps else ""),
                            ("aanwezig" + robots_extra) if audit.robots_present
                            else "ontbreekt")))
        factors.append(("sitemap.xml",
                        _st(audit.sitemap_present,
                            f"aanwezig, {audit.sitemap_url_count} URL's",
                            "niet gevonden")))
        factors.append(("llms.txt",
                        _st(audit.llms_txt, "aanwezig (klaar voor AI-zoekmachines)",
                            "ontbreekt")))
        sd_details = ", ".join(
            ("&#10003; " if audit.sd_checks.get(key) else "&#10007; ") + label
            for key, label in SD_CHECKLIST)
        factors.append(("Structured data (JSON-LD)",
                        _st(audit.sd_score >= 6,
                            f"{audit.sd_score}/{audit.sd_max} onderdelen",
                            f"{audit.sd_score}/{audit.sd_max} onderdelen")
                        + f'<br><small style="color:var(--muted)">{sd_details}</small>'))
        if audit.services_covered:
            covered = [s for s, ok, _ in audit.services_covered if ok]
            missing = [s for s, ok, _ in audit.services_covered if not ok]
            detail = ""
            if covered:
                detail += "gedekt: " + html.escape(", ".join(covered))
            if missing:
                detail += (" · " if detail else "") + \
                          "ontbreekt: " + html.escape(", ".join(missing))
            factors.append(("Dekking GMB-categorie&euml;n op site",
                            _st(audit.coverage_pct is not None and audit.coverage_pct >= 60,
                                f"{audit.coverage_pct:.0f}%",
                                f"{audit.coverage_pct:.0f}%")
                            + f'<br><small style="color:var(--muted)">{detail}</small>'))
        summary_meta = (f"{domain} · SD {audit.sd_score}/{audit.sd_max}"
                        f" · llms.txt {'&#10003;' if audit.llms_txt else '&#10007;'}")
        if audit.coverage_pct is not None:
            summary_meta += f" · dekking {audit.coverage_pct:.0f}%"
        titles = "".join(
            f"<li>{html.escape(t)} <small>({html.escape(urlparse(u).path or '/')})</small></li>"
            for u, t in audit.page_titles[:6])
        extra = (f"<ul class='titles'>{titles}</ul>" if titles else "")

    factor_rows = "".join(f"<tr><td>{label}</td><td class='wide'>{value}</td></tr>"
                          for label, value in factors)
    return f"""
      <details class="{cls}">
        <summary><b>#{row['pos']} {name}</b>{you}
          <span class="meta"> &mdash; {summary_meta}</span></summary>
        <div class="tblwrap"><table class="factors"><tbody>{factor_rows}</tbody></table></div>
        {extra}
      </details>"""


def audit_section_html(keyword: str, rows: list[dict],
                       audits: dict[str, tuple[str, SiteAudit]],
                       audit_top: int) -> str:
    if audit_top <= 0:
        return ""
    shown = rows[:audit_top]
    target = next((r for r in rows if r["is_target"]), None)
    if target and target not in shown:
        shown = shown + [target]
    rated = [r["rating"] for r in rows[:10] if r["rating"] is not None]
    reviewed = [r["reviews"] for r in rows[:10] if r["reviews"] is not None]
    avg_rating = sum(rated) / len(rated) if rated else None
    avg_reviews = sum(reviewed) / len(reviewed) if reviewed else None
    cards = "".join(
        audit_card_html(keyword, r,
                        audits.get(_audit_key(r), (None, None))[1],
                        avg_rating, avg_reviews)
        for r in shown)
    return f"""
      <h3>Waarom staan zij daar? &mdash; positie-indicatoren per bedrijf</h3>
      <p class="note">Dit zijn indicatoren die correleren met lokale rankings
      (nabijheid, relevantie, prominentie en website-signalen) &mdash; geen
      exacte weging van Google. De dienstenlijst van een Google Business Profile
      is niet publiek via de API; de dekking wordt daarom gemeten op de publieke
      GMB-categorie&euml;n van elk bedrijf.</p>
      {cards}"""


def _audit_key(row: dict) -> str:
    return row["website"] or normalize(row["name"])


def render_report(business: str, results: list[ScanResult], size: int, radius_km: float,
                  competitors: dict[str, list[dict]],
                  audits: dict[str, tuple[str, SiteAudit]],
                  center: tuple[float, float], audit_top: int, demo: bool) -> str:
    keywords = sorted({r.keyword for r in results})

    def stats(subset):
        found = [r for r in subset if r.rank is not None]
        pack = [r for r in subset if r.in_map_pack]
        avg = sum(r.rank for r in found) / len(found) if found else None
        return {
            "avg": nl_num(avg) if avg is not None else "–",
            "pack_pct": f"{100 * len(pack) / len(subset):.0f}%",
            "found_pct": f"{100 * len(found) / len(subset):.0f}%",
        }

    payload = {"grid": size, "center": {"lat": center[0], "lng": center[1],
                                        "name": business},
               "keywords": []}
    sections = []
    for i, keyword in enumerate(keywords):
        subset = sorted((r for r in results if r.keyword == keyword),
                        key=lambda r: (r.point.row, r.point.col))
        points = []
        for r in subset:
            points.append({
                "lat": round(r.point.lat, 6), "lng": round(r.point.lng, 6),
                "rank": r.rank,
                "rampIdx": ramp_index(r.rank) if r.rank is not None else None,
                "top3": r.top3,
            })
        payload["keywords"].append({"keyword": keyword, "points": points})
        s = stats(subset)
        sections.append(f"""
    <section class="kw">
      <h2>&ldquo;{html.escape(keyword)}&rdquo;</h2>
      <div class="tiles">
        <div class="tile"><span class="tile-v">{s['avg']}</span><span class="tile-l">gem. positie</span></div>
        <div class="tile"><span class="tile-v">{s['pack_pct']}</span><span class="tile-l">in map pack (top 3)</span></div>
        <div class="tile"><span class="tile-v">{s['found_pct']}</span><span class="tile-l">gevonden in top 20</span></div>
      </div>
      <div class="map" id="map-{i}"></div>
      <div class="legend">
        <span>positie 1</span><div class="swatches"></div><span>20+</span>
        <span style="margin-left:1rem;">&ndash; = niet gevonden &middot;
        rode speld = jouw GMB-locatie &middot; klik op een punt voor de top 3</span>
      </div>
      {competitor_table_html(competitors[keyword])}
      {audit_section_html(keyword, competitors[keyword], audits, audit_top)}
      <details>
        <summary>Alle metingen als tabel</summary>
        <div class="tblwrap" style="margin-top:.75rem;">
        <table>
          <thead><tr><th>Cel</th><th>Co&ouml;rdinaten</th><th class="num">Positie</th>
                     <th>Map pack</th><th>Top 3</th></tr></thead>
          <tbody>{''.join(
            f"<tr><td>{r.point.row},{r.point.col}</td>"
            f"<td>{r.point.lat:.4f}, {r.point.lng:.4f}</td>"
            f"<td class='num'>{r.rank if r.rank is not None else '–'}</td>"
            f"<td>{'ja' if r.in_map_pack else 'nee'}</td>"
            f"<td class='wide'>{html.escape(', '.join(r.top3))}</td></tr>"
            for r in subset)}</tbody>
        </table>
        </div>
      </details>
    </section>""")

    demo_note = ('<p class="note">Demo-modus: dit zijn gesimuleerde gegevens, '
                 'geen echte Google-resultaten.</p>' if demo else "")
    subtitle = (f"{size}&times;{size} raster &middot; straal {radius_km:g} km &middot; "
                f"positie 1&ndash;3 = map pack &middot; "
                f"gescand op {time.strftime('%d-%m-%Y %H:%M')}")
    return (REPORT_TEMPLATE
            .replace("__TITLE__", f"Map Pack scan &mdash; {html.escape(business)}")
            .replace("__SUBTITLE__", subtitle)
            .replace("__DEMO_NOTE__", demo_note)
            .replace("__SECTIONS__", "".join(sections))
            .replace("__PAYLOAD__", json.dumps(payload, ensure_ascii=False))
            .replace("__RAMP__", json.dumps(RAMP)))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Scan de lokale Google-ranking (map pack) van een bedrijf op een geo-grid.")
    parser.add_argument("--business", default="Voorbeeldbedrijf",
                        help="Bedrijfsnaam zoals die in Google Maps staat")
    parser.add_argument("--place-id", default=None,
                        help="Google Place ID (nauwkeuriger dan naam-matching; wordt ook "
                             "gebruikt als middelpunt als --lat/--lng ontbreken)")
    parser.add_argument("--keyword", action="append", default=None,
                        help="Zoekwoord; herhaal de vlag voor meerdere zoekwoorden")
    parser.add_argument("--lat", type=float, default=None, help="Breedtegraad middelpunt")
    parser.add_argument("--lng", type=float, default=None, help="Lengtegraad middelpunt")
    parser.add_argument("--radius-km", type=float, default=2.0,
                        help="Straal van het raster in km (standaard 2)")
    parser.add_argument("--grid", type=int, default=5,
                        help="Rastergrootte, 2-25 (bijv. 5, 7, 10 of 15; standaard 5)")
    parser.add_argument("--language", default="nl", help="Taalcode (standaard nl)")
    parser.add_argument("--region", default="NL", help="Regiocode (standaard NL)")
    parser.add_argument("--api-key", default=None,
                        help="Google Maps API key (of zet GOOGLE_MAPS_API_KEY)")
    parser.add_argument("--output", default="rapport",
                        help="Basisnaam voor outputbestanden (standaard 'rapport')")
    parser.add_argument("--delay", type=float, default=0.2,
                        help="Pauze in seconden tussen API-calls (standaard 0.2)")
    parser.add_argument("--audit-top", type=int, default=5,
                        help="Aantal topconcurrenten per zoekwoord voor de website-audit "
                             "(standaard 5, 0 = geen audit)")
    parser.add_argument("--audit-pages", type=int, default=6,
                        help="Max. pagina's per website in de audit (standaard 6)")
    parser.add_argument("--light", action="store_true",
                        help="Goedkopere API-velden: geen categorieën/websites/audit")
    parser.add_argument("--demo", action="store_true",
                        help="Draai met gesimuleerde data, zonder API key")
    args = parser.parse_args()

    keywords = args.keyword or ["voorbeeld zoekwoord"]
    if not 2 <= args.grid <= 25:
        parser.error("--grid moet tussen 2 en 25 liggen (bijv. 5, 7, 10 of 15).")
    if args.light and args.audit_top > 0:
        print("Let op: --light schakelt de website-audit uit (geen website-velden).")
        args.audit_top = 0

    api_key = args.api_key or os.getenv("GOOGLE_MAPS_API_KEY")
    if not args.demo and not api_key:
        parser.error("Geen API key gevonden. Geef --api-key mee, zet GOOGLE_MAPS_API_KEY "
                     "(evt. in een .env-bestand), of gebruik --demo om het zonder key te proberen.")

    # Middelpunt bepalen: expliciet, via de Place ID, of demo-standaard.
    if args.lat is not None and args.lng is not None:
        center = (args.lat, args.lng)
    elif args.demo:
        center = (52.3702, 4.8952)
    elif args.place_id:
        details = fetch_place_details(api_key, args.place_id)
        loc = details.get("location") or {}
        if "latitude" not in loc:
            parser.error("Kon de locatie van deze Place ID niet ophalen; geef --lat/--lng op.")
        center = (loc["latitude"], loc["longitude"])
        print(f"Middelpunt via Place ID: {center[0]:.5f}, {center[1]:.5f} "
              f"({details.get('displayName', {}).get('text', '')})")
    else:
        parser.error("Geef --lat en --lng op, of een --place-id als middelpunt.")

    field_mask = FIELD_MASK_LIGHT if args.light else FIELD_MASK_FULL
    grid = build_grid(center[0], center[1], args.radius_km, args.grid)
    spacing_km = (2 * args.radius_km) / (args.grid - 1) if args.grid > 1 else args.radius_km
    step_radius_m = max(400.0, spacing_km * 1000 / 2)

    total = len(grid) * len(keywords)
    if not args.demo and total > 150:
        print(f"Let op: deze scan doet {total} API-aanvragen "
              f"({args.grid}x{args.grid} raster x {len(keywords)} zoekwoord(en)). "
              f"Controleer je tegoed in de Google Cloud console.")

    results: list[ScanResult] = []
    done = 0
    for keyword in keywords:
        if args.demo:
            results.extend(demo_scan(args.business, keyword, grid, args.grid, center))
            done += len(grid)
        else:
            for point in grid:
                results.append(scan_point(api_key, args.business, args.place_id,
                                          keyword, point, step_radius_m,
                                          args.language, args.region, field_mask))
                done += 1
                print(f"\r[{done}/{total}] '{keyword}' @ {point.lat:.4f},{point.lng:.4f}   ",
                      end="", flush=True)
                time.sleep(args.delay)
    if not args.demo:
        print()

    competitors = {
        kw: aggregate_competitors([r for r in results if r.keyword == kw],
                                  args.business, args.place_id, center)
        for kw in sorted({r.keyword for r in results})
    }

    # Website-audit: top N per zoekwoord + het doelbedrijf, gededupliceerd.
    audits: dict[str, tuple[str, SiteAudit]] = {}
    if args.audit_top > 0:
        to_audit: dict[str, dict] = {}
        for rows in competitors.values():
            shown = rows[:args.audit_top]
            target = next((r for r in rows if r["is_target"]), None)
            if target and target not in shown:
                shown = shown + [target]
            for row in shown:
                if row["website"]:
                    to_audit.setdefault(_audit_key(row), row)
        if to_audit:
            print(f"\nWebsite-audit van {len(to_audit)} bedrijven...")
        for key, row in to_audit.items():
            services = place_services(row["types"])
            if args.demo:
                audit = demo_audit(row["name"], row["website"], services)
            else:
                print(f"  audit: {row['website']}")
                audit = audit_site(row["website"], services, max_pages=args.audit_pages)
            audits[key] = (row["name"], audit)

    csv_path = Path(f"{args.output}.csv")
    comp_path = Path(f"{args.output}_concurrenten.csv")
    audit_path = Path(f"{args.output}_audit.csv")
    html_path = Path(f"{args.output}.html")
    write_csv(results, csv_path)
    write_competitor_csv(competitors, comp_path)
    if audits:
        write_audit_csv(audits, audit_path)
    html_path.write_text(
        render_report(args.business, results, args.grid, args.radius_km,
                      competitors, audits, center, args.audit_top, args.demo),
        encoding="utf-8")

    found = [r for r in results if r.rank is not None]
    pack = [r for r in results if r.in_map_pack]
    print(f"\nScan klaar: {len(results)} metingen "
          f"({len(keywords)} zoekwoord(en) x {args.grid}x{args.grid} raster)")
    if found:
        print(f"  Gemiddelde positie (waar gevonden): "
              f"{sum(r.rank for r in found) / len(found):.1f}")
    print(f"  In map pack (top 3): {len(pack)}/{len(results)} "
          f"({100 * len(pack) / len(results):.0f}%)")
    print(f"  Rapport:      {html_path.resolve()}")
    print(f"  Metingen:     {csv_path.resolve()}")
    print(f"  Concurrenten: {comp_path.resolve()}")
    if audits:
        print(f"  Audit:        {audit_path.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
