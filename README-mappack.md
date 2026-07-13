# Google Map Pack Scanner

Een lokale-SEO-tool die op een geo-grid rond jouw locatie meet op welke positie
een bedrijf staat in de lokale Google-resultaten. Positie 1–3 is de **map pack**
(het kaartblok met drie bedrijven bovenaan Google). Het resultaat is een
HTML-rapport met de meetpunten op een **interactieve kaart** (OpenStreetMap),
een **concurrentie-analyse per zoekwoord** en CSV's met de ruwe data.

## Hoe het werkt

De scanner legt een raster (bijv. 5×5 punten) over het gebied rond je bedrijf.
Voor elk rasterpunt doet hij een zoekopdracht via de officiële **Google Places
API (Text Search)** met dat punt als locatie, en zoekt hij jouw bedrijf op in
de top 20 resultaten. Zo zie je niet één ranking, maar hoe je ranking verandert
per buurt — precies zoals tools als LocalFalcon dat doen.

> **Let op:** de Places API is de officiële en stabiele manier om lokale
> rankings te meten, maar de volgorde kan iets afwijken van wat een gebruiker
> in de echte map pack ziet (Google personaliseert die licht). Voor trends en
> vergelijking per gebied is dit de standaard-aanpak.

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
python mappack_scanner.py --demo --business "Bakkerij Jansen" --keyword "bakker"
```

Echte scan:

```bash
python mappack_scanner.py \
  --business "Bakkerij Jansen" \
  --keyword "bakker" --keyword "vers brood amsterdam" \
  --lat 52.3702 --lng 4.8952 \
  --radius-km 2 --grid 5 \
  --output rapport
```

Open daarna `rapport.html` in je browser.

### Opties

| Optie | Betekenis | Standaard |
|---|---|---|
| `--business` | Bedrijfsnaam zoals in Google Maps | – |
| `--place-id` | Google Place ID (nauwkeuriger dan naam-matching) | – |
| `--keyword` | Zoekwoord, herhaalbaar voor meerdere | – |
| `--lat` / `--lng` | Middelpunt van het raster | Amsterdam centrum |
| `--radius-km` | Straal van het raster in km | 2 |
| `--grid` | Rastergrootte, oneven (3, 5, 7, …) | 5 |
| `--language` / `--region` | Taal- en regiocode | `nl` / `NL` |
| `--delay` | Pauze tussen API-calls (seconden) | 0.2 |
| `--demo` | Gesimuleerde data, geen key nodig | uit |

### Kosten

Elke cel × elk zoekwoord = één Text Search-aanvraag. Een 5×5-raster met
2 zoekwoorden = 50 aanvragen. Google rekent per 1000 aanvragen (zie de actuele
prijzen in de Cloud Console); een klein maandelijks gratis tegoed is meestal
voldoende voor incidentele scans. Begin klein (`--grid 3`, één zoekwoord).

## Output

- **`rapport.html`** — per zoekwoord:
  - de meetpunten als gekleurde markers **op een interactieve kaart**
    (donkerder blauw = betere positie, `–` = niet gevonden in top 20; klik op
    een punt voor de map pack op die plek);
  - samenvattende statistieken (gemiddelde positie, % in de map pack);
  - een **concurrentietabel**: elk bedrijf dat in de top 20 voorkomt, gerangschikt
    op map-pack-aanwezigheid, met gemiddelde/beste positie, dekking, Google-
    beoordeling en aantal reviews — jouw bedrijf is gemarkeerd;
  - een volledige tabel met alle metingen.

  Werkt in licht en donker thema. Voor de kaarttegels is een internetverbinding
  nodig; zonder verbinding valt het rapport terug op een schematisch raster.
- **`rapport.csv`** — alle metingen: zoekwoord, cel, coördinaten, positie,
  wel/niet in de map pack en de top 3 per punt.
- **`rapport_concurrenten.csv`** — de concurrentie-analyse per zoekwoord:
  rang, bedrijf, % in de map pack, gemiddelde en beste positie, dekking,
  beoordeling en reviews.

## Tips voor je place-id

Zoek je bedrijf op in de [Place ID Finder](https://developers.google.com/maps/documentation/javascript/examples/places-placeid-finder)
en gebruik `--place-id` in plaats van naam-matching als je bedrijfsnaam vaak
voorkomt (bijv. ketens of generieke namen).
