"""Lufträume mit Namen und Funkfrequenzen aus open flightmaps (OpenAir-Snapshots) bauen.

Ausgabe: web/ofm/airspace.json (kompakt, Ring-Vereinfachung ca. 50 m, Koordinaten 4 Nachkommastellen).
Lizenz: open flightmaps, aeronautical data under a public license (siehe Fußzeile der App).

Die Download-Pfade je Land stehen auf https://openflightmaps.org/downloads/<land>/ hinter dem Button
"OPENAIR" (Download-Link). Zyklus (2612) bei neuem Datenstand anpassen.
"""
import io
import json
import math
import re
import sys
import urllib.request
import zipfile
from pathlib import Path

CYCLE = "2612"
# Länder: OFM-Kürzel im Pfad -> Dateiname im ZIP-Ordner, siehe Download-Buttons auf openflightmaps.org
# Land (ICAO-Präfix) -> Ordnername im OFM-Pfad (Österreich und Schweiz heißen dort lovv / lsas)
SOURCES = {
    "ed": "ed",    # Deutschland
    "li": "li",    # Italien
    "lo": "lovv",  # Österreich
    "ls": "lsas",  # Schweiz
}
OUT = Path(__file__).resolve().parent.parent / "web" / "ofm" / "airspace.json"
EPS_DEG = 0.0005  # Ring-Vereinfachung (~50 m)
FREQ_RE = re.compile(r"(?<![\d.])(1[0-3]\d\.\d{1,3})(?![\d])")


def url_for(country, folder):
    return f"https://snapshots.openflightmaps.org/live/{CYCLE}/openair/{folder}/latest/openair_{country}.zip"


def fetch_zip(country, folder):
    req = urllib.request.Request(url_for(country, folder), headers={"User-Agent": "querschnitt-build/1.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def dms_to_deg(d, m, s, hemi):
    v = float(d) + float(m) / 60.0 + (float(s) / 3600.0 if s else 0.0)
    return -v if hemi in ("S", "W") else v


DP_RE = re.compile(
    r"DP\s+(\d+):(\d+)(?::(\d+(?:\.\d+)?))?\s*([NS])\s+(\d+):(\d+)(?::(\d+(?:\.\d+)?))?\s*([EW])"
)


def parse_point(line):
    m = DP_RE.search(line)
    if not m:
        return None
    lat = dms_to_deg(m.group(1), m.group(2), m.group(3), m.group(4))
    lon = dms_to_deg(m.group(5), m.group(6), m.group(7), m.group(8))
    return lat, lon


def parse_limit(s):
    """OpenAir-Höhe -> (Fuß, über Grund?, Bezug).

    Der Bezug sagt, wie die Zahl zu lesen ist, und wird in die Ausgabe mitgenommen:
    "g" über Grund, "m" über MSL, "f" Flugfläche (Standarddruck 1013), "u" unbegrenzt.
    Früher ging das verloren: eine Flugfläche wurde als Fuß über MSL abgelegt und später
    auch so beschriftet, obwohl FL 245 nur bei QNH 1013 gleich 24 500 ft MSL ist.
    """
    t = s.strip()
    if re.match(r"^(GND|SFC)$", t, re.I):
        return 0.0, True, "g"
    if re.match(r"^UNL", t, re.I):
        return 60000.0, False, "u"
    m = re.match(r"^FL\s*(\d+)$", t, re.I)
    if m:
        return float(m.group(1)) * 100.0, False, "f"
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(m\s+)?(msl|agl|ft|m)?$", t, re.I)
    if not m:
        return None
    value = float(m.group(1))
    unit = (m.group(3) or "ft").lower()
    meters = bool(m.group(2)) or unit == "m"
    ft = value * 3.28084 if meters else value
    agl = unit == "agl"
    return ft, agl, ("g" if agl else "m")


def rdp(points, eps):
    """Ramer-Douglas-Peucker für eine offene Kette [(lat, lon), ...]."""
    if len(points) < 3:
        return points
    (x1, y1), (x2, y2) = points[0], points[-1]
    dx, dy = x2 - x1, y2 - y1
    norm = math.hypot(dx, dy) or 1e-12
    best, idx = -1.0, 0
    for i in range(1, len(points) - 1):
        x, y = points[i]
        d = abs(dy * (x - x1) - dx * (y - y1)) / norm
        if d > best:
            best, idx = d, i
    if best > eps:
        left = rdp(points[: idx + 1], eps)
        right = rdp(points[idx:], eps)
        return left[:-1] + right
    return [points[0], points[-1]]


def simplify_ring(pts, eps=EPS_DEG):
    """Ring vereinfachen. Geschlossene Ringe (erster = letzter Punkt) werden an dem Punkt geteilt,
    der am weitesten vom Start liegt, damit RDP nicht zusammenfällt."""
    if len(pts) < 4:
        return pts
    if pts[0] == pts[-1]:
        x0, y0 = pts[0]
        k = max(range(1, len(pts) - 1), key=lambda i: (pts[i][0] - x0) ** 2 + (pts[i][1] - y0) ** 2)
        a = rdp(pts[: k + 1], eps)
        b = rdp(pts[k:], eps)
        out = a + b[1:]
        return out[:-1] if len(out) > 3 and out[-1] == out[0] else out
    return rdp(pts, eps)


AC_CLASS = {"A": 0, "B": 1, "C": 2, "D": 3, "E": 4, "F": 5, "G": 6}


def class_for(ac, typ):
    """Klasse: 0 = A … 6 = G (ICAO, wie openAIP); 7 = gesperrt/eingeschränkt (R, P, Q, GP, TRA, TSA, TFR);
    8 = ohne Angabe. AC steht in OpenAir für die ICAO-Klasse."""
    a = (ac or "").strip().upper()
    if a in AC_CLASS:
        return AC_CLASS[a]
    if a in ("R", "P", "Q", "GP"):
        return 7  # gesperrt/eingeschränkt (eigene Farbe, keine ICAO-Klasse)
    t = (typ or "").upper()
    if t in ("R", "P", "Q", "TRA", "TSA", "TFR", "DANGER", "RESTRICTED", "PROHIBITED"):
        return 7
    return 8  # ohne Angabe


def parse_openair(text):
    records = []
    cur = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line or line.startswith("*"):
            continue
        if line.startswith("AC "):
            if cur:
                records.append(cur)
            cur = {"AC": line[3:].strip(), "pts": []}
            continue
        if cur is None:
            continue
        if line.startswith("DP "):
            p = parse_point(line)
            if p:
                cur["pts"].append(p)
        elif line.startswith(("AN ", "AY ", "AH ", "AL ")):
            cur[line[:2]] = line[3:].strip()
    if cur:
        records.append(cur)
    return records


def build():
    seen = set()
    out = []
    type_counts = {}
    for country, folder in SOURCES.items():
        data = fetch_zip(country, folder)
        zf = zipfile.ZipFile(io.BytesIO(data))
        name = next(n for n in zf.namelist() if "embedded/" in n and n.endswith("seeyou.openair.txt"))
        text = zf.read(name).decode("utf-8", "replace")
        recs = parse_openair(text)
        kept = 0
        for r in recs:
            pts = r["pts"]
            if len(pts) < 3 or "AH" not in r or "AL" not in r:
                continue
            lo = parse_limit(r["AL"])
            hi = parse_limit(r["AH"])
            if lo is None or hi is None:
                continue
            raw_name = r.get("AN", "Luftraum")
            freqs = []
            for f in FREQ_RE.findall(raw_name):
                f3 = f"{float(f):.3f}"
                if f3 not in freqs:
                    freqs.append(f3)
            clean = re.sub(r"\s+", " ", FREQ_RE.sub("", raw_name)).strip() or "Luftraum"
            typ = r.get("AY", "")
            type_counts[typ] = type_counts.get(typ, 0) + 1
            simp = simplify_ring(pts)
            if len(simp) < 3:
                continue
            ring = [[round(lon, 4), round(lat, 4)] for lat, lon in simp]
            key = (clean, round(lo[0]), round(hi[0]), round(pts[0][0], 3), round(pts[0][1], 3))
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "n": clean,
                "f": freqs,
                "t": typ,
                "c": class_for(r.get("AC", ""), typ),
                # Drittes Feld ist neu; aeltere Leser nehmen nur die ersten beiden.
                "lo": [round(lo[0]), 1 if lo[1] else 0, lo[2]],
                "hi": [round(hi[0]), 1 if hi[1] else 0, hi[2]],
                "r": ring,
            })
            kept += 1
        print(f"{country} ({folder}): {len(recs)} Datensätze, {kept} übernommen", file=sys.stderr)
    doc = {
        "source": f"open flightmaps OpenAir (Zyklus {CYCLE}), Länder DE, IT, AT, CH",
        "license": "open flightmaps, aeronautical data under a public license",
        "airspaces": out,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"geschrieben: {OUT} ({OUT.stat().st_size} Bytes, {len(out)} Lufträume)", file=sys.stderr)
    print("AY-Typen:", sorted(type_counts.items(), key=lambda kv: -kv[1])[:30], file=sys.stderr)


if __name__ == "__main__":
    build()
