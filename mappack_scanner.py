#!/usr/bin/env python3
"""Google Map Pack scanner.

Scant een geo-grid rond een middelpunt en bepaalt per rasterpunt op welke
positie een bedrijf staat in de lokale Google-resultaten (Places API Text
Search). Positie 1-3 = de "map pack". Output: CSV + HTML-rapport met heatmap.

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
    top3: list[str] = field(default_factory=list)
    matched_name: str | None = None

    @property
    def in_map_pack(self) -> bool:
        return self.rank is not None and self.rank <= MAP_PACK_SIZE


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
    rank = None
    matched = None
    top3 = []
    for i, place in enumerate(places, start=1):
        name = place.get("displayName", {}).get("text", "")
        if i <= MAP_PACK_SIZE:
            top3.append(name)
        if rank is None and is_match(business, name, place_id, place.get("id", "")):
            rank = i
            matched = name
    return ScanResult(keyword=keyword, point=point, rank=rank, top3=top3, matched_name=matched)


def demo_scan(business: str, keyword: str, grid: list[GridPoint], size: int) -> list[ScanResult]:
    """Nepdata: rank wordt slechter naarmate je verder van het midden zit."""
    rng = random.Random(hash((business, keyword)) & 0xFFFF)
    half = size // 2
    concurrenten = ["Concurrent De Groot", "Lokaal & Zo", "Van Dijk B.V.", "Buurtbedrijf Noord"]
    results = []
    for p in grid:
        dist = math.hypot(p.row - half, p.col - half)
        base = 1 + dist * 2.2 + rng.uniform(-1.5, 2.5)
        rank = None if base > 14 and rng.random() < 0.5 else max(1, min(20, round(base)))
        top3 = rng.sample(concurrenten, 3)
        if rank is not None and rank <= MAP_PACK_SIZE:
            top3[rank - 1] = business
        results.append(ScanResult(keyword=keyword, point=p, rank=rank, top3=top3,
                                  matched_name=business if rank else None))
    return results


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


# ---------------------------------------------------------------------------
# HTML-rapport
# ---------------------------------------------------------------------------

# Sequentiële blauwe ramp (gevalideerd): index 0 = beste positie (donkerst op
# licht; lichtst op donker, zodat "beste" in beide modi het meest opvalt).
RAMP_LIGHT = ["#0d366b", "#104281", "#184f95", "#1c5cab", "#256abf", "#2a78d6",
              "#3987e5", "#5598e7", "#6da7ec", "#86b6ef", "#9ec5f4", "#b7d3f6", "#cde2fb"]
RAMP_DARK = list(reversed(RAMP_LIGHT))


def ramp_index(rank: int) -> int:
    """Positie 1..20 -> ramp-index 0..12 (1 = meest verzadigd)."""
    if rank <= 10:
        return rank - 1
    if rank <= 15:
        return 10 + (rank - 11) // 3
    return 12


def render_report(business: str, results: list[ScanResult], size: int,
                  radius_km: float, demo: bool) -> str:
    keywords = sorted({r.keyword for r in results})
    half = size // 2

    def stats(subset):
        found = [r for r in subset if r.rank is not None]
        pack = [r for r in subset if r.in_map_pack]
        avg = sum(r.rank for r in found) / len(found) if found else None
        return {
            "avg": f"{avg:.1f}" if avg is not None else "–",
            "pack_pct": f"{100 * len(pack) / len(subset):.0f}%",
            "found_pct": f"{100 * len(found) / len(subset):.0f}%",
        }

    def grid_html(keyword: str) -> str:
        by_pos = {(r.point.row, r.point.col): r for r in results if r.keyword == keyword}
        cells = []
        for row in range(size):
            for col in range(size):
                r = by_pos[(row, col)]
                center = ' data-center="1"' if (row, col) == (half, half) else ""
                if r.rank is None:
                    cells.append(
                        f'<div class="cell nf" data-tip="Niet gevonden in top 20 · '
                        f'{r.point.lat:.4f}, {r.point.lng:.4f}"{center}>–</div>'
                    )
                else:
                    idx = ramp_index(r.rank)
                    ink = "light-ink" if idx <= 5 else "dark-ink"
                    tip = (f"Positie {r.rank} · {r.point.lat:.4f}, {r.point.lng:.4f}"
                           f" · Top 3: {', '.join(r.top3)}")
                    cells.append(
                        f'<div class="cell {ink}" data-ramp="{idx}" '
                        f'data-tip="{tip}"{center}>{r.rank}</div>'
                    )
        s = stats([r for r in results if r.keyword == keyword])
        return f"""
    <section class="kw">
      <h2>&ldquo;{keyword}&rdquo;</h2>
      <div class="tiles">
        <div class="tile"><span class="tile-v">{s['avg']}</span><span class="tile-l">gem. positie</span></div>
        <div class="tile"><span class="tile-v">{s['pack_pct']}</span><span class="tile-l">in map pack (top 3)</span></div>
        <div class="tile"><span class="tile-v">{s['found_pct']}</span><span class="tile-l">gevonden in top 20</span></div>
      </div>
      <div class="grid" style="grid-template-columns: repeat({size}, 1fr);">{''.join(cells)}</div>
    </section>"""

    def table_rows() -> str:
        rows = []
        for r in sorted(results, key=lambda x: (x.keyword, x.point.row, x.point.col)):
            rows.append(
                f"<tr><td>{r.keyword}</td><td>{r.point.row},{r.point.col}</td>"
                f"<td>{r.point.lat:.4f}, {r.point.lng:.4f}</td>"
                f"<td class='num'>{r.rank if r.rank is not None else '–'}</td>"
                f"<td>{'ja' if r.in_map_pack else 'nee'}</td>"
                f"<td>{', '.join(r.top3)}</td></tr>"
            )
        return "".join(rows)

    ramp_css_light = "".join(
        f'.cell[data-ramp="{i}"]{{background:{c};}}' for i, c in enumerate(RAMP_LIGHT))
    ramp_css_dark = "".join(
        f'.cell[data-ramp="{i}"]{{background:{c};}}' for i, c in enumerate(RAMP_DARK))
    demo_note = ('<p class="note">Demo-modus: dit zijn gesimuleerde gegevens, '
                 'geen echte Google-resultaten.</p>' if demo else "")

    return f"""<!doctype html>
<html lang="nl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Map Pack scan &mdash; {business}</title>
<style>
  :root {{
    --surface: #fcfcfb; --page: #f9f9f7; --ink: #0b0b0b; --ink-2: #52514e;
    --muted: #898781; --hairline: #e1e0d9; --nf-bg: #f0efec;
    --border: rgba(11,11,11,0.10);
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --surface: #1a1a19; --page: #0d0d0d; --ink: #ffffff; --ink-2: #c3c2b7;
      --muted: #898781; --hairline: #2c2c2a; --nf-bg: #383835;
      --border: rgba(255,255,255,0.10);
    }}
  }}
  * {{ box-sizing: border-box; margin: 0; }}
  body {{
    font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
    background: var(--page); color: var(--ink); padding: 2rem 1rem;
  }}
  main {{ max-width: 60rem; margin: 0 auto; }}
  h1 {{ font-size: 1.4rem; }}
  h2 {{ font-size: 1.05rem; margin: 0 0 .75rem; }}
  .sub {{ color: var(--ink-2); margin: .35rem 0 1.5rem; font-size: .9rem; }}
  .note {{ color: var(--ink-2); font-size: .85rem; margin-bottom: 1rem; }}
  .kw {{
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 10px; padding: 1.25rem; margin-bottom: 1.5rem;
  }}
  .tiles {{ display: flex; gap: 2rem; flex-wrap: wrap; margin-bottom: 1rem; }}
  .tile-v {{ font-size: 1.6rem; font-weight: 650; display: block; }}
  .tile-l {{ color: var(--ink-2); font-size: .8rem; }}
  .grid {{ display: grid; gap: 2px; max-width: 26rem; }}
  .cell {{
    aspect-ratio: 1; display: flex; align-items: center; justify-content: center;
    border-radius: 4px; font-size: .95rem; font-weight: 600; cursor: default;
  }}
  .cell.light-ink {{ color: #ffffff; }}
  .cell.dark-ink {{ color: #0b0b0b; }}
  @media (prefers-color-scheme: dark) {{
    .cell.light-ink {{ color: #0b0b0b; }}
    .cell.dark-ink {{ color: #ffffff; }}
  }}
  .cell.nf {{ background: var(--nf-bg); color: var(--muted); border: 1px dashed var(--muted); }}
  .cell[data-center] {{ outline: 2px solid var(--ink); outline-offset: -2px; }}
  {ramp_css_light}
  @media (prefers-color-scheme: dark) {{ {ramp_css_dark} }}
  .legend {{ display: flex; align-items: center; gap: .5rem; color: var(--ink-2);
             font-size: .8rem; margin-top: .75rem; }}
  .legend .swatches {{ display: flex; }}
  .legend .swatches span {{ width: 14px; height: 14px; display: inline-block; }}
  #tip {{
    position: fixed; pointer-events: none; display: none; z-index: 10;
    background: var(--surface); color: var(--ink); border: 1px solid var(--border);
    border-radius: 6px; padding: .4rem .6rem; font-size: .8rem; max-width: 22rem;
    box-shadow: 0 2px 10px rgba(0,0,0,.18);
  }}
  details {{ margin-top: 1rem; }}
  summary {{ cursor: pointer; color: var(--ink-2); }}
  .tbl {{ overflow-x: auto; margin-top: .75rem; }}
  table {{ border-collapse: collapse; width: 100%; font-size: .82rem;
           background: var(--surface); }}
  th, td {{ text-align: left; padding: .35rem .6rem; border-bottom: 1px solid var(--hairline); }}
  th {{ color: var(--ink-2); font-weight: 600; }}
  td.num {{ font-variant-numeric: tabular-nums; }}
</style>
</head>
<body>
<main>
  <h1>Map Pack scan &mdash; {business}</h1>
  <p class="sub">{size}&times;{size} raster &middot; straal {radius_km:g} km &middot;
     het omrande vakje is het middelpunt &middot; positie 1&ndash;3 = map pack</p>
  {demo_note}
  {''.join(grid_html(kw) for kw in keywords)}
  <div class="legend">
    <span>positie 1</span>
    <div class="swatches" id="legend-swatches"></div>
    <span>20+</span>
    <span style="margin-left:1rem;">&ndash; = niet gevonden</span>
  </div>
  <details>
    <summary>Alle resultaten als tabel</summary>
    <div class="tbl">
    <table>
      <thead><tr><th>Zoekwoord</th><th>Cel</th><th>Co&ouml;rdinaten</th>
                 <th>Positie</th><th>Map pack</th><th>Top 3</th></tr></thead>
      <tbody>{table_rows()}</tbody>
    </table>
    </div>
  </details>
</main>
<div id="tip"></div>
<script>
  const ramp = {json.dumps(RAMP_LIGHT)};
  const rampDark = {json.dumps(RAMP_DARK)};
  const mq = window.matchMedia("(prefers-color-scheme: dark)");
  const drawLegend = () => {{
    document.getElementById("legend-swatches").innerHTML =
      (mq.matches ? rampDark : ramp).map(c => `<span style="background:${{c}}"></span>`).join("");
  }};
  drawLegend();
  mq.addEventListener("change", drawLegend);
  const tip = document.getElementById("tip");
  document.querySelectorAll(".cell").forEach(cell => {{
    cell.addEventListener("mousemove", e => {{
      tip.textContent = cell.dataset.tip;
      tip.style.display = "block";
      tip.style.left = Math.min(e.clientX + 12, window.innerWidth - tip.offsetWidth - 8) + "px";
      tip.style.top = (e.clientY + 14) + "px";
    }});
    cell.addEventListener("mouseleave", () => tip.style.display = "none");
  }});
</script>
</body>
</html>
"""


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

    csv_path = Path(f"{args.output}.csv")
    html_path = Path(f"{args.output}.html")
    write_csv(results, csv_path)
    html_path.write_text(
        render_report(args.business, results, args.grid, args.radius_km, args.demo),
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
    print(f"  Rapport:  {html_path.resolve()}")
    print(f"  Ruwe data: {csv_path.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
