"""Flugplatzfrequenzen (Tower, sonst Info/Radio) aus open flightmaps (OFMX-Snapshots) bauen.

Ausgabe: web/ofm/freq.json, je Platz [Art, Frequenz, …], z. B. "EDJA": ["TWR", "126.855"].
Jede Frequenz gehört in OFMX zu einem Dienst des Platzes. Fluginformationsdienste (Langen Information),
ATIS, Rollkontrolle, Anflug, Segelflugstart und Ausweichfrequenzen bleiben draußen.
Dazu "as": Funkstelle der Lufträume, die in airspace.json keine Frequenz haben, und "fis": Sektoren des
Fluginformationsdienstes (Langen Information usw., "h" = Obergrenze in ft) als Rückfall, wenn zu einem Luftraum kein Dienst eingetragen ist, "aip": deutscher Platz, nach dem ein Luftraum ohne Dienst heißt (Verweis auf aip.aero).
Beginnt ein Text in "as" mit "~", ist nur der Fluginformationsdienst eingetragen, keine Freigabestelle.
Lizenz: open flightmaps, aeronautical data under a public license (siehe Fußzeile der App).
"""
import io
import json
import re
import sys
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from build_airspace_ofm import CYCLE, SOURCES, simplify_ring

OUT = Path(__file__).resolve().parent.parent / "web" / "ofm" / "freq.json"
OTHER_RE = re.compile(r"GROUND|\bGND\b|APRON|DELIVERY|ATIS|RADAR|APPROACH|\bAPP\b|ARRIVAL|DEPARTURE|START|SEGELFLUG"
                      r"|ROMEO|PIROL|O/R|EMERGENCY|HELIPAD")
MIL_COMMON = "122.100"  # gemeinsame militärische Frequenz: nur nennen, wenn der Platz keine eigene hat


def fetch_zip(country, folder):
    url = f"https://snapshots.openflightmaps.org/live/{CYCLE}/ofmx/{folder}/latest/ofmx_{country}.zip"
    req = urllib.request.Request(url, headers={"User-Agent": "querschnitt-build/1.0"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return r.read()


def kind_of(unit, service, sign):
    """Art der Platzfrequenz oder None, wenn es keine ist."""
    if OTHER_RE.search(sign):
        return None
    if unit == "TWR" and service == "TWR":
        return None if sign in ("INFO", "") else "TWR"  # "INFO" allein ist nur die Ansage zum Luftraumstatus
    if service not in ("AFIS", "INFO", "COM", "OTHER") or unit not in ("COM", "OTHER", "RAD"):
        return None
    if "RADIO" in sign:
        return "RADIO"
    return "INFO" if "INFO" in sign or service == "AFIS" else "AD"


def airport_freqs(root):
    unit_ap = {u.find("UniUid").get("mid"): u.findtext("AhpUid/codeId") for u in root.iter("Uni")}
    out = {}
    for f in root.iter("Fqy"):
        ser = f.find("FqyUid/SerUid")
        code = unit_ap.get(ser.find("UniUid").get("mid"))
        if not code or f.findtext("codeType") == "ALT":
            continue
        mhz = float(f.findtext("FqyUid/valFreqTrans") or 0)
        if not 118 <= mhz < 137:
            continue
        sign = " ".join(re.sub(r"\(.*?\)", " ", c.findtext("txtCallSign") or "") for c in f.iter("Cdl"))
        kind = kind_of(ser.findtext("UniUid/codeType"), ser.findtext("codeType"), " ".join(sign.upper().split()))
        if kind and (kind, f"{mhz:.3f}") not in out.setdefault(code, []):
            out[code].append((kind, f"{mhz:.3f}"))
    return out


def norm(s):
    s = unicodedata.normalize("NFKD", (s or "").upper()).encode("ascii", "ignore").decode()
    return re.sub(r"\W+", " ", s).strip()


def limit_ft(ase, which):
    v = ase.findtext(f"valDistVer{which}")
    if v is None:
        return None
    fl = ase.findtext(f"uomDistVer{which}") == "FL" or (which == "Upper" and v == "195")  # in LI einmal "195 FT", gemeint FL 195
    return round(float(v) * (100 if fl else 1))


# Welcher Dienst ist für welche Luftraumart zuständig (beste zuerst). FIS zählt hier nicht, dafür gibt es "fis".
RANK = {"CTR": ("TWR", "APP", "RADAR"), "RMZ": ("AFIS", "INFO", "TWR", "OTHER", "COM", "APP", "RADAR")}
RANK_ELSE = ("APP", "RADAR", "ACS", "TWR", "AFIS", "INFO", "OTHER", "COM")
SPARE = {"122.100", "123.300", "123.600"}  # gemeinsame militärische Frequenzen: nur, wenn es keine andere gibt


def radio(services, order, most=3):
    """Text "Rufzeichen Frequenz / Frequenz" des zuständigen Dienstes. Sind es mehr als `most` Frequenzen (Sektoren
    einer Bezirkskontrolle), lässt sich keine davon dem Luftraum zuordnen: dann None."""
    for want in order:
        hit = {(sign.title(), mhz) for typ, mhz, sign in services if typ == want and not re.search(r"\bMIL(ITARY)?\b", sign.upper())}
        own = {h for h in hit if h[1] not in SPARE} or hit
        if own:
            signs = {}
            for sign, mhz in sorted(own, key=lambda h: h[1]):
                signs.setdefault(sign, []).append(mhz)
            return " · ".join(f"{s} {' / '.join(m)}" for s, m in signs.items()) if len({m for _, m in own}) <= most else None
    return None


def read_ofmx(zf, part):
    """Dienste je Luftraum, Anflugdienste je Platzname und Umrisse aus einer OFMX-Datei."""
    names = [n for n in zf.namelist() if part in n]
    root = ET.fromstring(zf.read(next(n for n in names if not n.endswith(".xml"))))
    shape = {}
    for a in ET.fromstring(zf.read(next(n for n in names if n.endswith("ShapeExtension.xml")))).iter("Ase"):
        pts = [tuple(map(float, p.split(",")[:2])) for p in (a.findtext("gmlPosList") or "").split()]
        if len(pts) > 3:
            shape[a.get("mid")] = [(lat, lon) for lon, lat in pts]
    unit_ap = {u.find("UniUid").get("mid"): u.findtext("AhpUid/codeId") for u in root.iter("Uni")}
    by_ser, app = {}, {}
    for f in root.iter("Fqy"):
        ser = f.find("FqyUid/SerUid")
        mhz = float((re.match(r"[\d.]+", f.findtext("FqyUid/valFreqTrans") or "") or ["0"])[0])  # auch "124.950 MHz"
        if f.findtext("codeType") == "ALT" or not 118 <= mhz < 137 or abs(mhz - 121.5) < 0.001:
            continue
        sign = " ".join(re.sub(r"\(.*?\)", " ", f.findtext("Cdl/txtCallSign") or "").split())
        sign = re.sub(r"^(\w+) INFORMAZIONI (?=\1 INFORMATION$)", "", sign)
        row = (ser.findtext("codeType"), f"{mhz:.3f}", sign or ser.findtext("UniUid/txtName") or "")
        by_ser.setdefault(ser.get("mid"), []).append(row)
        if unit_ap.get(ser.find("UniUid").get("mid")) and row[0] in ("APP", "RADAR") and "GROUND" not in sign.upper():
            app.setdefault(norm(ser.findtext("UniUid/txtName")), []).append(row)
    tower = {}
    for u in root.iter("Uni"):
        code = unit_ap[u.find("UniUid").get("mid")]
        if u.findtext("UniUid/codeType") == "TWR" and re.match(r"ED[A-Z]{2}$", code or ""):
            tower[norm(u.findtext("UniUid/txtName"))] = code
    services = {}
    for s in root.iter("Sae"):
        services.setdefault(s.find("SaeUid/AseUid").get("mid"), []).extend(by_ser.get(s.find("SaeUid/SerUid").get("mid"), []))
    parent = {g.find("AdgUid/AseUid").get("mid"): g.find("AseUidSameExtent") for g in root.iter("Adg")
              if g.find("AseUidSameExtent") is not None}
    return root, shape, app, services, parent, tower


def airspace_radio(zips, missing):
    """missing: {(Name, unten, oben)} der Lufträume ohne Frequenz. Ergebnis {"Name|unten|oben": Text}
    und die Informationssektoren, kleinster zuerst."""
    out, fis, seen, app_all, places, out_info, how = {}, [], set(), {}, {}, {}, {"Dienst": 0, "Anflug des Platzes": 0}
    want = {(norm(n), lo, hi): (n, lo, hi) for n, lo, hi in missing}
    for part in ("/isolated/", "/embedded/"):
        for zf in zips:
            root, shape, app, services, parent, tower = read_ofmx(zf, part)
            places.update({k: v for k, v in tower.items() if k not in places})
            for k, v in app.items():
                app_all.setdefault(k, v)
            for a in root.iter("Ase"):
                uid = a.find("AseUid")
                mid, typ, name = uid.get("mid"), uid.findtext("codeType"), a.findtext("txtName") or ""
                up = parent.get(mid)
                serv = services.get(mid) or (services.get(up.get("mid")) if up is not None else None) or []
                if typ == "CLASS" and up is not None:
                    typ = up.findtext("codeType")
                hit = want.get((norm(f"{typ} {name}"), limit_ft(a, "Lower"), limit_ft(a, "Upper")))
                key = hit and "|".join(map(str, hit))
                if hit and key not in out:
                    r = radio(serv, RANK.get(typ, RANK_ELSE))
                    if r:
                        out[key] = r
                        how["Dienst"] += 1
                info = radio(serv, ("FIS",), 4)
                if hit and info and key not in out:
                    out_info.setdefault(key, "~" + info)
                sector = typ in ("SECTOR", "FIR") or (uid.get("region") == "LSAS" and re.match(r"(GENEVA|ZURICH) (NORTH|SOUTH)", name))
                if info and mid not in seen and shape.get(up.get("mid") if up is not None and mid not in shape else mid) \
                        and sector and not re.search("OVERFLOW|TERMINAL", name.upper()):
                    seen.add(mid)
                    ring = simplify_ring(shape.get(mid) or shape[up.get("mid")], 0.01)
                    area = abs(sum(p[0] * q[1] - q[0] * p[1] for p, q in zip(ring, ring[1:] + ring[:1]))) / 2
                    fis.append((area, info, limit_ft(a, "Upper") or 10000, ring))
    # TMA, die nach einem Platz heißt, ohne eingetragenen Dienst: der Anflugdienst dieses Platzes
    for n, lo, hi in missing:
        m = re.match(r"(?:TMA|TMZ) (.+?)(?: (?:[A-Z]|\d+))?$", norm(n))
        key = f"{n}|{lo}|{hi}"
        if m and key not in out and m.group(1) in app_all:
            r = radio(app_all[m.group(1)], ("APP", "RADAR"))
            if r:
                out[key] = r
                how["Anflug des Platzes"] += 1
    how["nur Information"] = len(out_info.keys() - out.keys())
    page = {}
    for n, lo, hi in missing:
        m = re.match(r"(?:TMA|TMZ|CTR) (.+?)(?: [A-Z](?: [A-Z])*)?$", norm(n))
        if m and f"{n}|{lo}|{hi}" not in out and m.group(1) in places:
            page[n] = places[m.group(1)]
    rows, dup = [], set()
    for _, text, top, ring in sorted(fis):
        row = {"t": text, "h": top, "r": [[round(lon, 3), round(lat, 3)] for lat, lon in ring]}
        if json.dumps(row) not in dup:
            dup.add(json.dumps(row))
            rows.append(row)
    return {**out_info, **out}, rows, page, how


def build():
    found, zips = {}, []
    for country, folder in SOURCES.items():
        zf = zipfile.ZipFile(io.BytesIO(fetch_zip(country, folder)))
        zips.append(zf)
        # erst das Land selbst, dann die mitgelieferten Nachbargebiete
        names = [n for part in ("/isolated/", "/embedded/") for n in zf.namelist() if part in n and not n.endswith(".xml")]
        n0 = len(found)
        for name in names:
            for code, lst in airport_freqs(ET.fromstring(zf.read(name))).items():
                if lst:
                    found.setdefault(code, (name, lst))
        print(f"{country} ({folder}): {len(names)} Dateien, {len(found) - n0} neue Plätze", file=sys.stderr)
    freq = {}
    for code, (_, lst) in sorted(found.items()):
        kind = next((k for k in ("TWR", "INFO", "RADIO", "AD") if any(x[0] == k for x in lst)), None)
        vals = [v for k, v in lst if k == kind]
        own = [v for v in vals if v != MIL_COMMON]
        freq[code] = [kind, *(own or vals)]
    spaces = json.loads(OUT.with_name("airspace.json").read_text(encoding="utf-8"))["airspaces"]
    missing = {(a["n"], a["lo"][0], a["hi"][0]) for a in spaces if not a["f"]}
    radio_of, fis, page, how = airspace_radio(zips, missing)
    print(f"Lufträume ohne Frequenz: {len(missing)}, ergänzt: {how}, Informationssektoren: {len(fis)}", file=sys.stderr)
    doc = {"source": f"open flightmaps OFMX (Zyklus {CYCLE})",
           "license": "open flightmaps, aeronautical data under a public license", "freq": freq, "as": dict(sorted(radio_of.items())),
           "fis": fis, "aip": dict(sorted(page.items()))}
    OUT.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"geschrieben: {OUT.name} ({OUT.stat().st_size} Bytes, {len(freq)} Plätze)", file=sys.stderr)


if __name__ == "__main__":
    build()
