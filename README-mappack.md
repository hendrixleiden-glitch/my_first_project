# Google Map Pack Scanner

Een lokale-SEO-tool die op een geo-grid rond jouw locatie meet op welke positie
een bedrijf staat in de lokale Google-resultaten. Positie 1–3 is de **map pack**
(het kaartblok met drie bedrijven bovenaan Google). Het resultaat is een
HTML-rapport met de meetpunten op een **interactieve kaart** (jouw GMB-locatie
centraal met een speld), een **concurrentie-analyse met categorieën**, een
**website-audit met positie-indicatoren per concurrent** en CSV's met alle
ruwe data.

## Hoe het werkt

De scanner legt een raster (bijv. 7×7, 10×10 of 15×15 punten) over het gebied
rond je bedrijf. Voor elk rasterpunt doet hij een zoekopdracht via de officiële
**Google Places API (Text Search)** met dat punt als locatie, en zoekt hij jouw
bedrijf op in de top 20 resultaten. Zo zie je niet één ranking, maar hoe je
ranking verandert per buurt — zoals tools als LocalFalcon en Semrush Local.

Daarna audit hij de websites van de topconcurrenten per zoekwoord:

- **robots.txt** — aanwezig? verwijst hij naar de sitemap? blokkeert hij niets?
- **sitemap.xml** — aanwezig, en hoeveel URL's?
- **paginatitels** — van de homepage en de belangrijkste pagina's
- **dekking van GMB-categorieën** — hoeveel van de (publieke) categorieën van
  hun bedrijfsprofiel komen terug in hun paginatitels of sitemap-URL's?
- **structured data (JSON-LD)** — 8-punts checklist: LocalBusiness-type, adres,
  geo-coördinaten, openingstijden, AggregateRating, diensten (Service/Offer),
  Organization/logo en breadcrumbs
- **llms.txt** — aanwezig (klaar voor AI-zoekmachines)?

Per concurrent bouwt het rapport daaruit een lijst **positie-indicatoren**:
afstand tot jouw locatie, zoekwoord in de bedrijfsnaam, categorie-match met het
zoekwoord, beoordeling en reviews t.o.v. het gemiddelde, plus alle
website-signalen hierboven.

> **Twee eerlijke kanttekeningen.** (1) De volgorde van de Places API kan iets
> afwijken van wat een gebruiker in de echte map pack ziet (Google
> personaliseert licht); voor trends en vergelijking per gebied is dit de
> standaard-aanpak. (2) De *dienstenlijst* van een Google Business Profile is
> niet publiek via de API — alleen de eigenaar kan die uitlezen. De dekking
> wordt daarom gemeten op de publieke GMB-*categorieën* van elk bedrijf.

## Installatie

```bash
pip install -r requirements-mappack.txt
```

Maak een API key aan in de [Google Cloud Console](https://console.cloud.google.com/),
schakel de **Places API (New)** in, en zet de key in een `.env`-bestand
(zie `.env.example`) of geef hem mee met `--api-key`.

## Gebruik

Eerst proberen zonder API key (gesimuleerde data):

```bash
python mappack_scanner.py --demo --business "Bakkerij Jansen" --keyword "bakker" --grid 10
```

Echte scan:

```bash
python mappack_scanner.py \
  --business "Bakkerij Jansen" \
  --keyword "bakker" --keyword "vers brood amsterdam" \
  --lat 52.3702 --lng 4.8952 \
  --radius-km 2 --grid 10 \
  --output rapport
```

Open daarna `rapport.html` in je browser.

### Opties

| Optie | Betekenis | Standaard |
|---|---|---|
| `--business` | Bedrijfsnaam zoals in Google Maps | – |
| `--place-id` | Google Place ID; nauwkeuriger matching én wordt het middelpunt als `--lat`/`--lng` ontbreken | – |
| `--keyword` | Zoekwoord, herhaalbaar voor meerdere | – |
| `--lat` / `--lng` | Middelpunt van het raster | via `--place-id` |
| `--radius-km` | Straal van het raster in km | 2 |
| `--grid` | Rastergrootte, 2–25 (bijv. 5, 7, 10, 15) | 5 |
| `--audit-top` | Aantal topconcurrenten per zoekwoord voor de website-audit (0 = uit) | 5 |
| `--audit-pages` | Max. pagina's per website in de audit | 6 |
| `--light` | Goedkopere API-velden; geen categorieën/websites/audit | uit |
| `--language` / `--region` | Taal- en regiocode | `nl` / `NL` |
| `--delay` | Pauze tussen API-calls (seconden) | 0.2 |
| `--demo` | Gesimuleerde data, geen key nodig | uit |

### Kosten

Elke cel × elk zoekwoord = één Text Search-aanvraag:

| Raster | Aanvragen per zoekwoord |
|---|---|
| 5×5 | 25 |
| 7×7 | 49 |
| 10×10 | 100 |
| 15×15 | 225 |

Let op: de volledige veldenset (categorieën, websites, locaties — nodig voor de
audit) valt bij Google in een **duurdere SKU** dan de basisvelden. Met `--light`
gebruik je de goedkopere velden, maar vervalt de categorie-kolom en de audit.
Check de actuele prijzen en je gratis maandtegoed in de Cloud Console en begin
klein (`--grid 5`, één zoekwoord). De website-audits zelf kosten niets — dat
zijn gewone webpagina-opvragingen buiten Google om.

## Output

- **`rapport.html`** — per zoekwoord:
  - de meetpunten als gekleurde markers **op een interactieve kaart**, met een
    **rode speld op jouw GMB-locatie** in het midden (donkerder blauw = betere
    positie, `–` = niet gevonden; klik op een punt voor de map pack op die plek);
  - samenvattende statistieken (gemiddelde positie, % in de map pack);
  - een **concurrentietabel**: rang, categorie, map-pack-aandeel (met balk),
    gemiddelde/beste positie, afstand tot jouw locatie, beoordeling en reviews —
    jouw bedrijf gemarkeerd;
  - **"Waarom staan zij daar?"** — per topconcurrent een uitklapbare kaart met
    alle positie-indicatoren (✓/✗) en de gevonden paginatitels;
  - een volledige tabel met alle metingen.

  Werkt in licht en donker thema. Voor de kaarttegels is een internetverbinding
  nodig; zonder verbinding valt het rapport terug op een schematisch raster.
- **`rapport.csv`** — alle metingen: zoekwoord, cel, coördinaten, positie,
  wel/niet in de map pack en de top 3 per punt.
- **`rapport_concurrenten.csv`** — de concurrentie-analyse per zoekwoord,
  inclusief categorie, afstand en website.
- **`rapport_audit.csv`** — de volledige website-audit per bedrijf: robots.txt,
  sitemap (+ aantal URL's), llms.txt, alle 8 structured-data-checks en de
  dienstendekking.

## Tips voor je place-id

Zoek je bedrijf op in de [Place ID Finder](https://developers.google.com/maps/documentation/javascript/examples/places-placeid-finder)
en gebruik `--place-id` in plaats van naam-matching als je bedrijfsnaam vaak
voorkomt (bijv. ketens of generieke namen). Met een place-id hoef je ook geen
`--lat`/`--lng` op te geven: de scanner centreert het raster dan automatisch op
je vestiging.
