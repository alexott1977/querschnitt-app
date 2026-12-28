#!/usr/bin/env python3
"""Start- und Landebahnen aus open flightmaps (OFMX) in eine kleine Datei fuer die Web-App.

Warum diese Quelle und nicht openAIP: OFMX nennt die Laengeneinheit ausdruecklich
("520 M") und liefert den rechtweisenden Kurs je Bahnrichtung ("163"). Bei openAIP
sind die Einheitencodes nicht dokumentiert, und ein Wert wie 1706 laesst sich nicht
zuverlaessig als Meter oder Fuss erkennen - Schaenis haette so eine dreimal zu lange
Bahn bekommen. Hier wird nichts geraten.

Daten: open flightmaps (OFMA General Users' License) - frei nutzbar, auch gewerblich,
unter Nennung der Quelle. Kein amtliches Luftfahrtprodukt.
"""
import io, json, re, sys, urllib.request, zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

ZYKLUS = "2613"
# Verzeichnisnamen sind uneinheitlich (ls liegt unter lsas, lo unter lovv) - darum fest.
GEBIETE = {"ed": "ed", "ls": "lsas", "lo": "lovv", "li": "li", "lf": "lf"}
URL = "https://snapshots.openflightmaps.org/live/{z}/ofmx/{d}/latest/ofmx_{r}.zip"
FT = 0.3048
# Plausibilitaet. Nicht zum Raten der Einheit - die steht in den Daten -, sondern als
# Netz gegen kaputte Saetze: was hier nicht hineinpasst, wird weggelassen statt gezeichnet.
MIN_M, MAX_M = 50, 6000


def grad(s):
    """OFMX schreibt Koordinaten als 47.17154725N oder 009.03951725E."""
    if not s:
        return None
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([NSEW])\s*$", s)
    if not m:
        return None
    v = float(m.group(1))
    return -v if m.group(2) in "SW" else v


def meter(wert, einheit):
    if wert is None:
        return None
    try:
        v = float(wert)
    except ValueError:
        return None
    u = (einheit or "M").upper()
    if u == "FT":
        v *= FT
    elif u == "KM":
        v *= 1000
    elif u == "NM":
        v *= 1852
    return v


def hole(region, verz):
    url = URL.format(z=ZYKLUS, d=verz, r=region)
    req = urllib.request.Request(url, headers={"User-Agent": "vision3d-build/1.0"})
    with urllib.request.urlopen(req, timeout=180) as r:
        roh = r.read()
    z = zipfile.ZipFile(io.BytesIO(roh))
    name = next(n for n in z.namelist() if n.endswith(".ofmx") and "/isolated/" in n)
    return ET.parse(io.BytesIO(z.read(name))).getroot()


def lies(wurzel):
    plaetze = {}
    for a in wurzel.iter("Ahp"):
        u = a.find("AhpUid")
        if u is None:
            continue
        code = (u.findtext("codeId") or "").strip().upper()
        la, lo = grad(a.findtext("geoLat")), grad(a.findtext("geoLong"))
        if not re.fullmatch(r"[A-Z]{4}", code) or la is None or lo is None:
            continue
        e = meter(a.findtext("valElev"), a.findtext("uomDistVer"))
        plaetze[code] = {
            "n": (a.findtext("txtName") or "").strip(),
            "la": round(la, 5), "lo": round(lo, 5),
            "e": round(e) if e is not None else None,
            "b": [],
        }
    # Rechtweisende Kurse je Bahnrichtung einsammeln: (Platz, Bahn) -> {Richtung: Kurs}
    kurse = {}
    for d in wurzel.iter("Rdn"):
        u = d.find("RdnUid")
        ru = u.find("RwyUid") if u is not None else None
        au = ru.find("AhpUid") if ru is not None else None
        if au is None:
            continue
        brg = d.findtext("valTrueBrg")
        if brg is None:
            continue
        try:
            brg = round(float(brg))
        except ValueError:
            continue
        schl = ((au.findtext("codeId") or "").upper(), (ru.findtext("txtDesig") or "").strip())
        kurse.setdefault(schl, {})[(u.findtext("txtDesig") or "").strip()] = brg
    for x in wurzel.iter("Rwy"):
        u = x.find("RwyUid")
        au = u.find("AhpUid") if u is not None else None
        if au is None:
            continue
        code = (au.findtext("codeId") or "").upper()
        if code not in plaetze:
            continue
        kennung = (u.findtext("txtDesig") or "").strip()
        laenge = meter(x.findtext("valLen"), x.findtext("uomDimRwy"))
        breite = meter(x.findtext("valWid"), x.findtext("uomDimRwy"))
        if laenge is None or not (MIN_M <= laenge <= MAX_M):
            continue          # ohne brauchbare Laenge wird nicht gezeichnet
        k = kurse.get((code, kennung), {})
        bahn = {"k": kennung, "l": round(laenge), "s": (x.findtext("codeComposition") or "").upper() or None}
        if breite and 5 <= breite <= 200:
            bahn["w"] = round(breite)
        if k:
            bahn["h"] = sorted(k.values())
        plaetze[code]["b"].append(bahn)
    return {c: p for c, p in plaetze.items() if p["b"]}


def main():
    alle, fehler = {}, []
    for region, verz in GEBIETE.items():
        try:
            teil = lies(hole(region, verz))
            alle.update(teil)
            print(f"  {region}: {len(teil)} Plaetze", file=sys.stderr)
        except Exception as e:
            fehler.append(f"{region}: {e}")
            print(f"  {region} FEHLER: {e}", file=sys.stderr)
    if not alle:
        print("Keine Daten - Abbruch, alte Datei bleibt stehen.", file=sys.stderr)
        return 1
    aus = {
        "zyklus": ZYKLUS,
        "stand": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "quelle": "open flightmaps (OFMA General Users' License)",
        "hinweis": "Kein amtliches Luftfahrtprodukt. Nicht zur alleinigen Flugplanung.",
        "fehler": fehler or None,
        "plaetze": alle,
    }
    ziel = sys.argv[1] if len(sys.argv) > 1 else "web/data/bahnen.json"
    with io.open(ziel, "w", encoding="utf-8", newline="\n") as f:
        json.dump(aus, f, ensure_ascii=False, separators=(",", ":"))
    print(f"{len(alle)} Plaetze, {sum(len(p['b']) for p in alle.values())} Bahnen -> {ziel}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
