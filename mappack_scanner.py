#!/usr/bin/env python3
"""Google Map Pack scanner.

Scant een geo-grid rond een middelpunt en bepaalt per rasterpunt op welke
positie een bedrijf staat in de lokale Google-resultaten (Places API Text
Search). Positie 1-3 = de "map pack". Legt per meetpunt de volledige top 20
vast, zodat ook concurrenten geanalyseerd kunnen worden.

Output: CSV's (metingen + concurrenten) en een HTML-rapport met de meetpunten
op een interactieve kaart, samenvattende statistieken en een
concurrentie-overzicht per zoekwoord.

Gebruik:
    python mappack_scanner.py --business "Bakkerij Jansen" \
        --keyword "bakker" --keyword "vers brood" \
        --lat 52.3702 --lng 4.8952 --radius-km 2 --grid 5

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

import requests

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

PLACES_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
FIELD_MASK = ",".join(
    [
        "places.id",
        "places.displayName",
        "places.formattedAddress",
        "places.rating",
        "places.userRatingCount",
    ]
)
MAX_RESULTS = 20  # pageSize-limiet van de Places API
MAP_PACK_SIZE = 3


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
    if size % 2 == 0:
        raise ValueError("Rastergrootte moet oneven zijn zodat het middelpunt een cel is.")
    half = size // 2
    step_km = radius_km / half if half else 0.0
    km_per_deg_lat = 111.32
    km_per_deg_lng = 111.32 * math.cos(math.radians(lat))
    points = []
    for row in range(size):
        for col in range(size):
            d_north = (half - row) * step_km
            d_east = (col - half) * step_km
            points.append(
                GridPoint(
                    row=row,
                    col=col,
                    lat=lat + d_north / km_per_deg_lat,
                    lng=lng + d_east / km_per_deg_lng,
                )
            )
    return points


def normalize(name: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", name.casefold()).strip()


def is_match(target: str, candidate: str, place_id: str | None, candidate_id: str) -> bool:
    if place_id:
        return candidate_id == place_id
    a, b = normalize(target), normalize(candidate)
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.8


def search_places(api_key: str, keyword: str, point: GridPoint, radius_m: float,
                  language: str, region: str) -> list[dict]:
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
        "X-Goog-FieldMask": FIELD_MASK,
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
               point: GridPoint, radius_m: float, language: str, region: str) -> ScanResult:
    places = search_places(api_key, keyword, point, radius_m, language, region)
    listings = []
    rank = None
    matched = None
    for i, place in enumerate(places, start=1):
        name = place.get("displayName", {}).get("text", "")
        listings.append({
            "id": place.get("id", ""),
            "name": name,
            "rating": place.get("rating"),
            "reviews": place.get("userRatingCount"),
        })
        if rank is None and is_match(business, name, place_id, place.get("id", "")):
            rank = i
            matched = name
    return ScanResult(keyword=keyword, point=point, rank=rank,
                      listings=listings, matched_name=matched)


DEMO_COMPETITORS = [
    "Concurrent De Groot", "Lokaal & Zo", "Van Dijk B.V.", "Buurtbedrijf Noord",
    "Firma Willemsen", "De Gouden Korenaar", "Broodhuys Centrum", "Meesters & Zonen",
    "'t Hoekje", "Ambacht aan de Gracht", "Nieuwmarkt Speciaal", "De Kleine Winst",
]


def demo_scan(business: str, keyword: str, grid: list[GridPoint], size: int) -> list[ScanResult]:
    """Nepdata: rank wordt slechter naarmate je verder van het midden zit."""
    rng = random.Random(hash((business, keyword)) & 0xFFFF)
    half = size // 2
    comps = []
    for name in DEMO_COMPETITORS:
        crng = random.Random(hash((keyword, name)) & 0xFFFF)
        comps.append({
            "id": "demo-" + normalize(name).replace(" ", "-"),
            "name": name,
            "strength": crng.uniform(1.0, 9.0),
            "rating": round(crng.uniform(3.4, 4.9), 1),
            "reviews": crng.randint(15, 900),
        })
    target = {
        "id": "demo-doelbedrijf",
        "name": business,
        "rating": round(rng.uniform(4.0, 4.9), 1),
        "reviews": rng.randint(40, 600),
    }
    results = []
    for p in grid:
        dist = math.hypot(p.row - half, p.col - half)
        target_score = 9.5 - dist * 2.0 + rng.uniform(-1.5, 1.5)
        scored = [(c["strength"] + rng.uniform(-1.2, 1.2), c) for c in comps]
        if target_score > 0.5:
            scored.append((target_score, target))
        scored.sort(key=lambda t: -t[0])
        listings = [{"id": c["id"], "name": c["name"], "rating": c["rating"],
                     "reviews": c["reviews"]} for _, c in scored[:MAX_RESULTS]]
        rank = next((i for i, l in enumerate(listings, 1) if l["id"] == target["id"]), None)
        results.append(ScanResult(keyword=keyword, point=p, rank=rank, listings=listings,
                                  matched_name=business if rank else None))
    return results


def aggregate_competitors(results: list[ScanResult], business: str,
                          place_id: str | None) -> list[dict]:
    """Statistieken per bedrijf over alle meetpunten van één zoekwoord."""
    n_points = len(results)
    agg: dict[str, dict] = {}
    for r in results:
        for i, l in enumerate(r.listings, start=1):
            key = l["id"] or normalize(l["name"])
            rec = agg.setdefault(key, {
                "name": l["name"], "ranks": [], "pack": 0,
                "rating": l.get("rating"), "reviews": l.get("reviews"),
                "is_target": is_match(business, l["name"], place_id, l["id"]),
            })
            rec["ranks"].append(i)
            if i <= MAP_PACK_SIZE:
                rec["pack"] += 1
    rows = []
    for rec in agg.values():
        rows.append({
            "name": rec["name"],
            "avg_rank": sum(rec["ranks"]) / len(rec["ranks"]),
            "best_rank": min(rec["ranks"]),
            "pack_pct": 100 * rec["pack"] / n_points,
            "cover_pct": 100 * len(rec["ranks"]) / n_points,
            "rating": rec["rating"],
            "reviews": rec["reviews"],
            "is_target": rec["is_target"],
        })
    rows.sort(key=lambda r: (-r["pack_pct"], r["avg_rank"]))
    for i, row in enumerate(rows, start=1):
        row["pos"] = i
    return rows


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
        writer.writerow(["keyword", "rang", "bedrijf", "in_map_pack_pct",
                         "gem_positie", "beste_positie", "dekking_top20_pct",
                         "beoordeling", "reviews", "is_doelbedrijf"])
        for keyword, rows in by_keyword.items():
            for row in rows:
                writer.writerow([
                    keyword, row["pos"], row["name"],
                    f"{row['pack_pct']:.0f}", f"{row['avg_rank']:.1f}",
                    row["best_rank"], f"{row['cover_pct']:.0f}",
                    row["rating"] if row["rating"] is not None else "",
                    row["reviews"] if row["reviews"] is not None else "",
                    "ja" if row["is_target"] else "nee",
                ])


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
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --surface: #1a1a19; --page: #0d0d0d; --ink: #ffffff; --ink-2: #c3c2b7;
      --muted: #898781; --hairline: #2c2c2a; --nf-bg: #383835;
      --border: rgba(255,255,255,0.10); --accent: #3987e5;
      --target-wash: rgba(57,135,229,0.14);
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
  .map { height: 430px; border-radius: 8px; border: 1px solid var(--border); }
  .map-fallback { padding: .75rem; color: var(--ink-2); font-size: .85rem; }
  .fallback-grid { display: grid; gap: 2px; max-width: 22rem; margin-top: .5rem; }
  .fallback-grid .cell { aspect-ratio: 1; display: flex; align-items: center;
    justify-content: center; border-radius: 4px; font-weight: 600; font-size: .9rem; }
  .legend { display: flex; align-items: center; gap: .5rem; color: var(--ink-2);
            font-size: .8rem; margin-top: .6rem; flex-wrap: wrap; }
  .legend .swatches { display: flex; }
  .legend .swatches span { width: 14px; height: 14px; display: inline-block; }
  .pt-wrap { background: none; border: none; }
  .pt {
    width: 34px; height: 34px; border-radius: 50%;
    display: flex; align-items: center; justify-content: center;
    font-weight: 650; font-size: .82rem; border: 2px solid #ffffff;
    box-shadow: 0 1px 4px rgba(0,0,0,.35);
    font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
  }
  .pt.center { outline: 2px solid #0b0b0b; outline-offset: 1px; }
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
  .bar-cell { min-width: 11rem; }
  .bar-track { position: relative; background: var(--nf-bg); border-radius: 3px;
               height: 14px; overflow: hidden; }
  .bar-fill { position: absolute; inset: 0 auto 0 0; background: var(--accent);
              border-radius: 3px; }
  .bar-cell .pct { margin-left: .5rem; font-variant-numeric: tabular-nums; }
  .bar-row { display: flex; align-items: center; }
  .bar-row .bar-track { flex: 1; }
  details { margin-top: 1rem; }
  summary { cursor: pointer; color: var(--ink-2); }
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
  const cls = "pt" + (p.rank === null ? " nf" : "") + (p.center ? " center" : "");
  const style = p.rank === null ? "" :
    `background:${ramp[p.rampIdx]};color:${p.rampIdx <= 5 ? "#ffffff" : "#0b0b0b"}`;
  return `<div class="${cls}" style="${style}">${p.rank === null ? "\\u2013" : p.rank}</div>`;
}

function popupHtml(kw, p) {
  const pos = p.rank === null ? "Niet gevonden in top 20" : `Positie ${p.rank}`;
  const top3 = p.top3.map(n => `<li>${esc(n)}</li>`).join("");
  return `<div class="pop"><b>${pos}</b><br>` +
         `<small>${p.lat.toFixed(4)}, ${p.lng.toFixed(4)}${p.center ? " \\u00b7 middelpunt" : ""}</small>` +
         `<br><small>Map pack hier:</small><ol>${top3}</ol></div>`;
}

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
    if (p.center) { cell.style.outline = "2px solid var(--ink)"; cell.style.outlineOffset = "-2px"; }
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
                             iconSize: [34, 34], iconAnchor: [17, 17] });
    L.marker([p.lat, p.lng], { icon }).addTo(map).bindPopup(popupHtml(kw, p));
  });
  map.fitBounds(bounds, { padding: [34, 34] });
});

document.querySelectorAll(".legend .swatches").forEach(el => {
  el.innerHTML = ramp.map(c => `<span style="background:${c}"></span>`).join("");
});
</script>
</body>
</html>
"""


def competitor_table_html(rows: list[dict], max_rows: int = 10) -> str:
    shown = rows[:max_rows]
    target = next((r for r in rows if r["is_target"]), None)
    if target and target not in shown:
        shown = shown + [target]
    body = []
    for r in shown:
        name = html.escape(r["name"])
        you = '<span class="you">jij</span>' if r["is_target"] else ""
        rating = nl_num(r["rating"]) if r["rating"] is not None else "–"
        reviews = f"{r['reviews']:,}".replace(",", ".") if r["reviews"] is not None else "–"
        cls = ' class="target"' if r["is_target"] else ""
        body.append(
            f"<tr{cls}><td class='num'>{r['pos']}</td>"
            f"<td class='wide'>{name}{you}</td>"
            f"<td class='bar-cell'><div class='bar-row'><div class='bar-track'>"
            f"<div class='bar-fill' style='width:{r['pack_pct']:.0f}%'></div></div>"
            f"<span class='pct'>{r['pack_pct']:.0f}%</span></div></td>"
            f"<td class='num'>{nl_num(r['avg_rank'])}</td>"
            f"<td class='num'>{r['best_rank']}</td>"
            f"<td class='num'>{r['cover_pct']:.0f}%</td>"
            f"<td class='num'>{rating}</td>"
            f"<td class='num'>{reviews}</td></tr>"
        )
    return f"""
      <h3>Concurrentie in de map pack</h3>
      <div class="tblwrap">
      <table>
        <thead><tr><th class="num">#</th><th>Bedrijf</th><th>In map pack</th>
          <th class="num">Gem. positie</th><th class="num">Beste</th>
          <th class="num">Dekking top 20</th><th class="num">Beoordeling</th>
          <th class="num">Reviews</th></tr></thead>
        <tbody>{''.join(body)}</tbody>
      </table>
      </div>"""


def render_report(business: str, results: list[ScanResult], size: int, radius_km: float,
                  competitors: dict[str, list[dict]], demo: bool) -> str:
    keywords = sorted({r.keyword for r in results})
    half = size // 2

    def stats(subset):
        found = [r for r in subset if r.rank is not None]
        pack = [r for r in subset if r.in_map_pack]
        avg = sum(r.rank for r in found) / len(found) if found else None
        return {
            "avg": nl_num(avg) if avg is not None else "–",
            "pack_pct": f"{100 * len(pack) / len(subset):.0f}%",
            "found_pct": f"{100 * len(found) / len(subset):.0f}%",
        }

    payload = {"grid": size, "keywords": []}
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
                "center": (r.point.row, r.point.col) == (half, half),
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
        <span style="margin-left:1rem;">&ndash; = niet gevonden &middot; omrand = middelpunt
        &middot; klik op een punt voor de top 3</span>
      </div>
      {competitor_table_html(competitors[keyword])}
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
                        help="Google Place ID (nauwkeuriger dan naam-matching)")
    parser.add_argument("--keyword", action="append", default=None,
                        help="Zoekwoord; herhaal de vlag voor meerdere zoekwoorden")
    parser.add_argument("--lat", type=float, default=52.3702, help="Breedtegraad middelpunt")
    parser.add_argument("--lng", type=float, default=4.8952, help="Lengtegraad middelpunt")
    parser.add_argument("--radius-km", type=float, default=2.0,
                        help="Straal van het raster in km (standaard 2)")
    parser.add_argument("--grid", type=int, default=5,
                        help="Rastergrootte (oneven, bijv. 3, 5 of 7; standaard 5)")
    parser.add_argument("--language", default="nl", help="Taalcode (standaard nl)")
    parser.add_argument("--region", default="NL", help="Regiocode (standaard NL)")
    parser.add_argument("--api-key", default=None,
                        help="Google Maps API key (of zet GOOGLE_MAPS_API_KEY)")
    parser.add_argument("--output", default="rapport",
                        help="Basisnaam voor outputbestanden (standaard 'rapport')")
    parser.add_argument("--delay", type=float, default=0.2,
                        help="Pauze in seconden tussen API-calls (standaard 0.2)")
    parser.add_argument("--demo", action="store_true",
                        help="Draai met gesimuleerde data, zonder API key")
    args = parser.parse_args()

    keywords = args.keyword or ["voorbeeld zoekwoord"]
    if args.grid % 2 == 0 or args.grid < 1:
        parser.error("--grid moet een oneven getal >= 1 zijn (bijv. 3, 5, 7).")

    api_key = args.api_key or os.getenv("GOOGLE_MAPS_API_KEY")
    if not args.demo and not api_key:
        parser.error("Geen API key gevonden. Geef --api-key mee, zet GOOGLE_MAPS_API_KEY "
                     "(evt. in een .env-bestand), of gebruik --demo om het zonder key te proberen.")

    grid = build_grid(args.lat, args.lng, args.radius_km, args.grid)
    step_radius_m = max(500.0, (args.radius_km / max(args.grid // 2, 1)) * 1000 / 2)

    results: list[ScanResult] = []
    total = len(grid) * len(keywords)
    done = 0
    for keyword in keywords:
        if args.demo:
            results.extend(demo_scan(args.business, keyword, grid, args.grid))
            done += len(grid)
        else:
            for point in grid:
                results.append(scan_point(api_key, args.business, args.place_id,
                                          keyword, point, step_radius_m,
                                          args.language, args.region))
                done += 1
                print(f"\r[{done}/{total}] '{keyword}' @ {point.lat:.4f},{point.lng:.4f}   ",
                      end="", flush=True)
                time.sleep(args.delay)
    if not args.demo:
        print()

    competitors = {
        kw: aggregate_competitors([r for r in results if r.keyword == kw],
                                  args.business, args.place_id)
        for kw in sorted({r.keyword for r in results})
    }

    csv_path = Path(f"{args.output}.csv")
    comp_path = Path(f"{args.output}_concurrenten.csv")
    html_path = Path(f"{args.output}.html")
    write_csv(results, csv_path)
    write_competitor_csv(competitors, comp_path)
    html_path.write_text(
        render_report(args.business, results, args.grid, args.radius_km,
                      competitors, args.demo),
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
