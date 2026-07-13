"""Website-audit voor Map Pack-concurrenten.

Scant per website de technische SEO-signalen die meewegen (of correleren) met
lokale rankings: robots.txt, sitemap.xml, paginatitels, structured data
(JSON-LD), llms.txt en de dekking van de GMB-categorieën/diensten op de site.
"""

import json
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse
import xml.etree.ElementTree as ET

import requests

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; MapPackScanner/1.0; lokale SEO-audit)"}
TIMEOUT = 12
MAX_SITEMAP_URLS = 1000
MAX_CHILD_SITEMAPS = 3

# Checklist voor "volledige" structured data van een lokaal bedrijf.
SD_CHECKLIST = [
    ("local_business", "LocalBusiness-type (of subtype)"),
    ("address", "Adres (PostalAddress)"),
    ("geo", "Geo-coördinaten"),
    ("opening_hours", "Openingstijden"),
    ("aggregate_rating", "Beoordelingen (AggregateRating)"),
    ("services", "Diensten (Service/Offer/OfferCatalog)"),
    ("organization", "Organization / logo"),
    ("breadcrumb", "Breadcrumbs (BreadcrumbList)"),
]

LOCAL_BUSINESS_HINT = re.compile(
    r'"@type"\s*:\s*"?(?:\w*(?:LocalBusiness|Store|Restaurant|Bakery|Cafe|Dentist|'
    r'Plumber|Electrician|HairSalon|AutoRepair|Attorney|Physician|RealEstateAgent|'
    r'HomeAndConstructionBusiness|ProfessionalService|MedicalBusiness|FoodEstablishment))',
    re.IGNORECASE)


@dataclass
class SiteAudit:
    website: str
    reachable: bool = False
    robots_present: bool = False
    robots_sitemaps: list = field(default_factory=list)
    robots_blocks_all: bool = False
    sitemap_present: bool = False
    sitemap_url_count: int = 0
    llms_txt: bool = False
    page_titles: list = field(default_factory=list)   # [(url, title)]
    sd_types: list = field(default_factory=list)      # gevonden @type-waarden
    sd_checks: dict = field(default_factory=dict)     # checklist-key -> bool
    services_covered: list = field(default_factory=list)  # [(dienst, bool, vindplaats)]
    error: str = ""

    @property
    def sd_score(self) -> int:
        return sum(1 for v in self.sd_checks.values() if v)

    @property
    def sd_max(self) -> int:
        return len(SD_CHECKLIST)

    @property
    def coverage_pct(self) -> float | None:
        if not self.services_covered:
            return None
        return 100 * sum(1 for _, ok, _ in self.services_covered if ok) / len(self.services_covered)


def _fetch(url: str) -> tuple[int, str]:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
        return resp.status_code, resp.text or ""
    except requests.RequestException:
        return 0, ""


def _base_url(website: str) -> str:
    if not website.startswith(("http://", "https://")):
        website = "https://" + website
    parsed = urlparse(website)
    return f"{parsed.scheme}://{parsed.netloc}"


def _parse_robots(text: str) -> tuple[list[str], bool]:
    sitemaps = []
    blocks_all = False
    current_agents: list[str] = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        key = key.lower()
        if key == "sitemap" and value:
            sitemaps.append(value)
        elif key == "user-agent":
            current_agents.append(value)
        elif key == "disallow" and value == "/" and "*" in current_agents:
            blocks_all = True
    return sitemaps, blocks_all


def _sitemap_urls(base: str, robots_sitemaps: list[str]) -> list[str]:
    candidates = robots_sitemaps or [
        urljoin(base, "/sitemap.xml"),
        urljoin(base, "/sitemap_index.xml"),
        urljoin(base, "/wp-sitemap.xml"),
    ]
    urls: list[str] = []
    for candidate in candidates:
        status, text = _fetch(candidate)
        if status != 200 or "<" not in text:
            continue
        try:
            root = ET.fromstring(text.encode() if isinstance(text, str) else text)
        except ET.ParseError:
            continue
        tag = root.tag.rsplit("}", 1)[-1]
        locs = [el.text.strip() for el in root.iter()
                if el.tag.rsplit("}", 1)[-1] == "loc" and el.text]
        if tag == "sitemapindex":
            for child in locs[:MAX_CHILD_SITEMAPS]:
                c_status, c_text = _fetch(child)
                if c_status != 200:
                    continue
                try:
                    c_root = ET.fromstring(c_text.encode())
                except ET.ParseError:
                    continue
                urls.extend(el.text.strip() for el in c_root.iter()
                            if el.tag.rsplit("}", 1)[-1] == "loc" and el.text)
        else:
            urls.extend(locs)
        if urls:
            break
    return urls[:MAX_SITEMAP_URLS]


def _extract_title(html_text: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.IGNORECASE | re.DOTALL)
    if not match:
        return ""
    title = re.sub(r"\s+", " ", match.group(1)).strip()
    return re.sub(r"&amp;", "&", title)[:200]


def _extract_jsonld(html_text: str) -> list[str]:
    blocks = re.findall(
        r'<script[^>]+type\s*=\s*["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html_text, re.IGNORECASE | re.DOTALL)
    return [b.strip() for b in blocks if b.strip()]


def _collect_types(obj) -> list[str]:
    types = []
    if isinstance(obj, dict):
        t = obj.get("@type")
        if isinstance(t, str):
            types.append(t)
        elif isinstance(t, list):
            types.extend(str(x) for x in t)
        for value in obj.values():
            types.extend(_collect_types(value))
    elif isinstance(obj, list):
        for item in obj:
            types.extend(_collect_types(item))
    return types


def _norm_tokens(text: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", text.casefold()) if len(t) > 3}


def _check_service_coverage(services: list[str], page_titles: list[tuple[str, str]],
                            sitemap_urls: list[str]) -> list[tuple[str, bool, str]]:
    slug_tokens = set()
    for url in sitemap_urls:
        slug_tokens |= _norm_tokens(urlparse(url).path)
    title_tokens = set()
    for _, title in page_titles:
        title_tokens |= _norm_tokens(title)
    covered = []
    for service in services:
        tokens = _norm_tokens(service.replace("_", " "))
        if not tokens:
            continue
        if tokens & title_tokens:
            covered.append((service, True, "paginatitel"))
        elif tokens & slug_tokens:
            covered.append((service, True, "URL in sitemap"))
        else:
            covered.append((service, False, ""))
    return covered


def audit_site(website: str, services: list[str], max_pages: int = 6) -> SiteAudit:
    """Voer de volledige audit uit voor één website."""
    audit = SiteAudit(website=website)
    base = _base_url(website)

    status, home_html = _fetch(base)
    if status == 0:
        audit.error = "website niet bereikbaar"
        return audit
    audit.reachable = True

    r_status, r_text = _fetch(urljoin(base, "/robots.txt"))
    if r_status == 200 and "<html" not in r_text[:300].casefold():
        audit.robots_present = True
        audit.robots_sitemaps, audit.robots_blocks_all = _parse_robots(r_text)

    sitemap_urls = _sitemap_urls(base, audit.robots_sitemaps)
    audit.sitemap_present = bool(sitemap_urls)
    audit.sitemap_url_count = len(sitemap_urls)

    l_status, l_text = _fetch(urljoin(base, "/llms.txt"))
    audit.llms_txt = l_status == 200 and bool(l_text.strip()) \
        and "<html" not in l_text[:300].casefold()

    # Homepage + de "belangrijkste" sitemap-pagina's (kortste paden eerst).
    page_candidates = sorted(
        (u for u in sitemap_urls if u.rstrip("/") != base),
        key=lambda u: (urlparse(u).path.count("/"), len(u)))
    pages = [(base, home_html)]
    for url in page_candidates[:max_pages - 1]:
        p_status, p_html = _fetch(url)
        if p_status == 200:
            pages.append((url, p_html))

    jsonld_blocks: list[str] = []
    for url, page_html in pages:
        title = _extract_title(page_html)
        if title:
            audit.page_titles.append((url, title))
        jsonld_blocks.extend(_extract_jsonld(page_html))

    all_jsonld = "\n".join(jsonld_blocks)
    types: set[str] = set()
    for block in jsonld_blocks:
        try:
            types.update(_collect_types(json.loads(block)))
        except (json.JSONDecodeError, ValueError):
            continue
    audit.sd_types = sorted(types)
    audit.sd_checks = {
        "local_business": bool(LOCAL_BUSINESS_HINT.search(all_jsonld)),
        "address": '"address"' in all_jsonld or "PostalAddress" in types,
        "geo": '"geo"' in all_jsonld or "GeoCoordinates" in types,
        "opening_hours": "openingHours" in all_jsonld,
        "aggregate_rating": "AggregateRating" in types or "aggregateRating" in all_jsonld,
        "services": bool({"Service", "Offer", "OfferCatalog"} & types),
        "organization": "Organization" in types or '"logo"' in all_jsonld,
        "breadcrumb": "BreadcrumbList" in types,
    }

    audit.services_covered = _check_service_coverage(services, audit.page_titles, sitemap_urls)
    return audit
