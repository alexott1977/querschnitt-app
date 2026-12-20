"""GAFOR-Routen (Österreich) und Webcams für die Karte bauen.

Eingaben:
  - KMZ von hubair.de (gafor_austria_e005_2018-12-08.kmz): Linien der Routen
  - Max. Geländehöhe je Route laut AIP, von https://www.hubair.de/gafor-routes-alps.html
    (Hubair nennt "Max elevation along route (acc. AIP)" – das ist keine Mindestflughöhe)
  - Webcams mit Link von flyalps.de (WordPress-Endpunkt /wp-json/flugwetter/v1/webcams)

Ausgabe: web/gafor.json. Webcams werden nur übernommen, wenn sie einen Link haben
und höchstens 3 km von einer GAFOR-Route entfernt liegen; sie erhalten die nächste Route.
Nur Links, keine Bilder oder Einbettungen.
"""
import html
import json
import math
import re
import sys
import unicodedata
import urllib.request
import zipfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "web" / "gafor.json"
WEBCAM_URL = "https://www.flyalps.de/wp-json/flugwetter/v1/webcams"
WEBCAM_MAX_KM = 3.0
# Schweizer Webcams: Liste auf jetag.ch (Name in der Liste -> ICAO des Platzes, Koordinaten aus web/data/airports.json)
JETAG_URL = "https://www.jetag.ch/livecam/135-livecam.html?layout=blog"
CH_CAMS = {
    "Altenrhein": "LSZR", "Ambri": "LSPM", "Bern-Belp aéroport": "LSZB", "Bad Ragaz S/E": "LSZE",
    "Bad Ragaz N/W": "LSZE", "Bex": "LSGB", "Beromünster": "LSZO", "Biel": "LSZP", "Birrfeld West": "LSZF",
    "Birrfeld East": "LSZF", "Bressaucourt 1": "LSZQ", "Bressaucourt 2": "LSZQ", "Buochs 1": "LSZC",
    "Buochs 2": "LSZC", "Buttwil": "LSZU", "Dittingen": "LSPD", "Ecuvillens W": "LSGE", "Ecuvillens O": "LSGE",
    "Eplatures": "LSGC", "Fricktal NW": "LSZI", "Fricktal NO": "LSZI", "Grenchen": "LSZG", "Gruyère": "LSGT",
    "Kägiswil NE/SE": "LSPG", "Langenthal": "LSPL", "La Blécherette Nord": "LSGL", "La Blécherette Sud": "LSGL",
    "Lugano": "LSZA", "Locarno": "LSZL", "Lommis 1": "LSZT", "Lommis 2": "LSZT", "Mollis N": "LSZM",
    "Mollis S": "LSZM", "Môtiers 1": "LSTO", "Môtiers 2": "LSTO", "Neuchatel E": "LSGN", "Neuchatel W": "LSGN",
    "Reichenbach 1": "LSGR", "Reichenbach 2": "LSGR", "Saanen 1": "LSGK", "Saanen 2": "LSGK", "Samedan W": "LSZS",
    "Samedan E": "LSZS", "Schänis": "LSZX", "Schindellegi": "LSXS", "Sion 1": "LSGS", "Speck-Fehraltorf.": "LSZK",
    "St. Stephan": "LSTS", "Thun": "LSZW", "Triengen 1": "LSPN", "Triengen 2": "LSPN", "Wangen - Lachen 1": "LSPV",
    "Wangen - Lachen 2": "LSPV", "Yverdon": "LSGY", "Zurich-Kloten": "LSZH", "Zweisimmen": "LSTZ",
}
AIRPORTS_JSON = ROOT / "web" / "data" / "airports.json"

# Max. Geländehöhe laut AIP (ft), Schlüssel = Name in der KMZ ohne " e005"
# Quelle: hubair.de, Stand der Seite Dezember 2026. "not in AIP" sind Alternativen ohne AIP-Angabe.
MAX_ELEV_FT = {
    "10 Kempten-Fernpass-Insbruck": (4300, True),
    "10b Kempten-Fernpass-Insbruck (Imst)": (4300, True),
    "11 Hohenems-Arlberg-Innsbruck": (6000, True),
    "12 Innsbruck-Inntal-Kufstein": (2000, True),
    "13 Kufstein-Chiemsee-Salzburg": (2000, True),
    "20 Innsbruck-Gerlospass-Zell/See": (5000, True),
    "21 Zell am See-Wagrainer Höhe-Radstadt": (3200, True),
    "40 Zell am See-Felbertauern-Lienz": (8500, True),
    "41 Lienz-Drautal-Spittal an der Drau": (2300, True),
    "42 Spittal an der Drau-Drautal-Klagenfurt": (2200, True),
    "49 Innsbruck-Finstermünzpass-Samedan": (5600, True),
    "50 Innsbruck-Brennerpass-Bozen": (5000, True),
    "51 Bozen-Bruneck-Lienz": (5000, True),
    "55 Kufstein-Grießenpass-Zell am See": (3300, True),
    "60 Salzburg-Annaberg Lammertal-Radstadt": (3500, True),
    "61 Radstadt-Radstädter Tauern-Mauterndorf": (6000, True),
    "62 Mauterndorf-Katschberg-Spittal a.d. Drau": (5500, True),
    "63 Klagenfurt-Tarvisio-Udine": (3600, True),
    "72 Klagenfurt-Seeberg-Ljubljana": (4100, True),
    "72 Alternative Ferlach LOKG": (2300, False),
    "72 Alternative Maria Rain": (1800, False),
}


def kml_routes(kmz_path):
    with zipfile.ZipFile(kmz_path) as z:
        kml = z.read("doc.kml").decode("utf-8", "replace")
    routes = []
    for pm in re.findall(r"<Placemark>(.*?)</Placemark>", kml, re.S):
        name = re.search(r"<name>(.*?)</name>", pm, re.S).group(1).strip()
        name = unicodedata.normalize("NFC", re.sub(r"\s+e005$", "", name))
        coords = re.search(r"<coordinates>(.*?)</coordinates>", pm, re.S).group(1).split()
        pts = []
        for c in coords:
            p = c.split(",")
            pts.append([round(float(p[1]), 5), round(float(p[0]), 5)])  # [lat, lon]
        number = name.split(" ", 1)[0]
        routes.append({"id": number, "name": name, "coords": pts})
    return routes


def dist_km(lat1, lon1, lat2, lon2):
    kx = math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot((lon2 - lon1) * 111.2 * kx, (lat2 - lat1) * 111.2)


def seg_dist_km(lat, lon, a, b):
    """Abstand Punkt–Strecke (km), lokale Ebene."""
    kx = math.cos(math.radians(lat))
    px, py = lon * 111.2 * kx, lat * 111.2
    ax, ay = a[1] * 111.2 * kx, a[0] * 111.2
    bx, by = b[1] * 111.2 * kx, b[0] * 111.2
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def fetch_webcams():
    req = urllib.request.Request(WEBCAM_URL, headers={"User-Agent": "querschnitt-build/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def jetag_cams():
    """Schweizer Webcams aus der jetag-Liste: Name, Quell-Link und Platz (Koordinaten aus OurAirports)."""
    req = urllib.request.Request(JETAG_URL, headers={"User-Agent": "querschnitt-build/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        src = r.read().decode("utf-8", "replace")
    urls = {}
    for href, text in re.findall(r'<a[^>]*href="(https?://[^"]+)"[^>]*>(.*?)</a>', src, re.S):
        t = html.unescape(re.sub(r"<[^>]+>", "", text)).strip()
        urls.setdefault(t, html.unescape(href))
    airports = {a["code"]: a for a in json.loads(AIRPORTS_JSON.read_text(encoding="utf-8"))}
    cams, per_place = [], {}
    for name, icao in CH_CAMS.items():
        url = urls.get(name)
        ap = airports.get(icao)
        if not url or not ap:
            print(f"Schweiz übersprungen: {name} ({icao})", file=sys.stderr)
            continue
        k = per_place.get(icao, 0)
        per_place[icao] = k + 1
        # Mehrere Kameras am gleichen Platz leicht versetzen (ca. 220 m je Kamera)
        cams.append({"name": name, "url": url, "lat": round(ap["lat"] + 0.002 * k, 5), "lon": round(ap["lon"], 5),
                     "route": None, "place": f"{icao} {ap['name']}", "country": "CH"})
    return cams


# Schweizer GAFOR-Strecken: Namen und Bezugshöhen (ft AMSL) lt. GAFOR-Streckenübersicht
# (MeteoSwiss/Skyguide). Es gibt kein freies Linien-KMZ, daher werden die Strecken schematisch
# über die genannten Eckpunkte gezeichnet (Koordinaten der Orte/Flugplätze, grob gerundet).
CH_WP = {
    "Basel": (47.590, 7.529), "Schaffhausen": (47.700, 8.630), "Altenrhein": (47.485, 9.561),
    "Genève": (46.238, 6.109), "Morges": (46.511, 6.498), "Grenchen": (47.182, 7.417),
    "Bremgarten": (47.350, 8.343), "Zürich": (47.458, 8.548), "Attikon": (47.490, 8.840),
    "Montreux": (46.433, 6.911), "Romont": (46.696, 6.918), "Fribourg": (46.803, 7.151),
    "Neuenegg": (46.898, 7.300), "Bern": (46.914, 7.497), "Sursee": (47.172, 8.110),
    "Spiez": (46.686, 7.680), "Meiringen": (46.743, 8.110), "Brünig": (46.758, 8.138),
    "Küssnacht": (47.087, 8.441), "Goldau": (47.049, 8.547), "Sion": (46.219, 7.327),
    "Brig": (46.319, 7.988), "Simplonpass": (46.250, 8.031), "Domodossola": (46.117, 8.292),
    "Luino": (45.999, 8.742), "Lugano": (46.004, 8.906), "Langenbruck": (47.347, 7.769),
    "Gemmipass": (46.393, 7.628), "Grimselpass": (46.561, 8.342), "Gotthardpass": (46.558, 8.566),
    "Biasca": (46.359, 8.971), "Horgen": (47.261, 8.600), "Weesen": (47.133, 9.099),
    "Ragaz": (47.005, 9.504), "Lukmanierpass": (46.566, 8.802), "Lenzerheide": (46.728, 9.558),
    "Julierpass": (46.472, 9.733), "Samedan": (46.534, 9.884), "Malojapass": (46.403, 9.696),
    "Menaggio": (46.022, 9.237),
}
CH_ROUTES = [
    ("01", "Basel - Schaffhausen", ["Basel", "Schaffhausen"], 1600),
    ("02", "Schaffhausen - Altenrhein", ["Schaffhausen", "Altenrhein"], 1600),
    ("11", "Genève - Morges - Grenchen", ["Genève", "Morges", "Grenchen"], 1900),
    ("12", "Grenchen - Bremgarten - Zürich", ["Grenchen", "Bremgarten", "Zürich"], 1900),
    ("13", "Zürich - Attikon - Altenrhein", ["Zürich", "Attikon", "Altenrhein"], 1900),
    ("21", "Montreux - Romont - Fribourg - Neuenegg - Bern", ["Montreux", "Romont", "Fribourg", "Neuenegg", "Bern"], 2900),
    ("22", "Bern - Sursee - Bremgarten - Zürich", ["Bern", "Sursee", "Bremgarten", "Zürich"], 2900),
    ("32", "Spiez - Meiringen", ["Spiez", "Meiringen"], 1900),
    ("33", "Meiringen - Brünig - Küssnacht - Goldau", ["Meiringen", "Brünig", "Küssnacht", "Goldau"], 3600),
    ("41", "Genève - Montreux", ["Genève", "Montreux"], 1600),
    ("42", "Montreux - Sion", ["Montreux", "Sion"], 1600),
    ("43", "Sion - Brig", ["Sion", "Brig"], 2300),
    ("44", "Brig - Simplonpass - Domodossola", ["Brig", "Simplonpass", "Domodossola"], 6800),
    ("45", "Domodossola - Luino - Lugano", ["Domodossola", "Luino", "Lugano"], 1600),
    ("51", "Basel - Langenbruck - Grenchen", ["Basel", "Langenbruck", "Grenchen"], 2600),
    ("52", "Grenchen - Bern - Spiez", ["Grenchen", "Bern", "Spiez"], 1900),
    ("53", "Spiez - Gemmipass - Sion", ["Spiez", "Gemmipass", "Sion"], 7700),
    ("61", "Meiringen - Grimselpass - Brig", ["Meiringen", "Grimselpass", "Brig"], 7200),
    ("71", "Zürich - Bremgarten - Goldau", ["Zürich", "Bremgarten", "Goldau"], 1900),
    ("72", "Goldau - Gotthardpass - Biasca", ["Goldau", "Gotthardpass", "Biasca"], 7200),
    ("73", "Biasca - Lugano", ["Biasca", "Lugano"], 1900),
    ("81", "Zürich - Horgen - Weesen", ["Zürich", "Horgen", "Weesen"], 1600),
    ("82", "Weesen - Ragaz", ["Weesen", "Ragaz"], 1600),
    ("83", "Ragaz - Lukmanierpass - Biasca", ["Ragaz", "Lukmanierpass", "Biasca"], 6500),
    ("91", "Altenrhein - Ragaz", ["Altenrhein", "Ragaz"], 1600),
    ("92", "Ragaz - Lenzerheide - Julierpass - Samedan", ["Ragaz", "Lenzerheide", "Julierpass", "Samedan"], 7500),
    ("93", "Samedan - Malojapass - Menaggio - Lugano", ["Samedan", "Malojapass", "Menaggio", "Lugano"], 6200),
]


def ch_routes():
    out = []
    for num, label, wps, ft in CH_ROUTES:
        coords = [[round(CH_WP[w][0], 5), round(CH_WP[w][1], 5)] for w in wps]
        out.append({"id": "CH" + num, "name": num + " " + label, "coords": coords,
                    "maxFt": ft, "aip": True, "country": "CH", "schematic": True})
    return out


def build(kmz_path):
    routes = kml_routes(kmz_path)
    for r in routes:
        key = r["name"]
        if key in MAX_ELEV_FT:
            r["maxFt"], r["aip"] = MAX_ELEV_FT[key]
        else:
            r["maxFt"], r["aip"] = None, False
            print(f"ohne Höhenangabe: {key}", file=sys.stderr)
    missing = [k for k in MAX_ELEV_FT if k not in {r["name"] for r in routes}]
    if missing:
        print("in KMZ nicht gefunden:", missing, file=sys.stderr)
    routes += ch_routes()   # Schweizer GAFOR-Strecken (schematisch) anhängen

    cams = []
    for f in fetch_webcams().get("features", []):
        p = f.get("properties", {})
        url = p.get("url")
        g = f.get("geometry") or {}
        if not url or g.get("type") != "Point":
            continue
        lon, lat = g["coordinates"]
        best = (WEBCAM_MAX_KM, None)
        for r in routes:
            c = r["coords"]
            for i in range(len(c) - 1):
                d = seg_dist_km(lat, lon, c[i], c[i + 1])
                if d < best[0]:
                    best = (d, r["id"])
        if best[1] is None:
            continue
        cams.append({"name": p.get("name", "Webcam"), "url": url, "lat": round(lat, 5), "lon": round(lon, 5),
                     "route": best[1], "km": round(best[0], 2)})

    cams += jetag_cams()
    doc = {
        "built": date.today().isoformat(),
        "routesSource": "GAFOR-Routen Österreich (KMZ e005, hubair.de, Daten 2018-12-08)",
        "routesSourceCH": "Schweizer GAFOR-Strecken und Bezugshöhen lt. GAFOR-Streckenübersicht (MeteoSwiss/Skyguide); Linien schematisch über die genannten Eckpunkte.",
        "maxElevSource": "Max. Geländehöhe entlang der Route lt. AIP, hubair.de",
        "webcamSource": "Webcam-Links: flyalps.de (Österreich) und jetag.ch Livecam-Liste (Schweiz); nur Verweise auf die Quellen der Betreiber",
        "disclaimer": "Keine Navigationsdaten. GAFOR-Linien ersetzen nicht die amtliche Flugvorbereitung und die AIP.",
        "routes": routes,
        "webcams": cams,
    }
    OUT.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"geschrieben: {OUT} ({OUT.stat().st_size} Bytes, {len(routes)} Routen, {len(cams)} Webcams)", file=sys.stderr)


if __name__ == "__main__":
    build(sys.argv[1])
