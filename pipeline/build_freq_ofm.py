"""Flugplatzfrequenzen (Tower, sonst Info/Radio) aus open flightmaps (OFMX-Snapshots) bauen.

Ausgabe: web/ofm/freq.json, je Platz [Art, Frequenz, …], z. B. "EDJA": ["TWR", "126.855"].
Jede Frequenz gehört in OFMX zu einem Dienst des Platzes. Fluginformationsdienste (Langen Information),
ATIS, Rollkontrolle, Anflug, Segelflugstart und Ausweichfrequenzen bleiben draußen.
Lizenz: open flightmaps, aeronautical data under a public license (siehe Fußzeile der App).
"""
import io
import json
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from build_airspace_ofm import CYCLE, SOURCES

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


def build():
    found = {}
    for country, folder in SOURCES.items():
        zf = zipfile.ZipFile(io.BytesIO(fetch_zip(country, folder)))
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
    doc = {"source": f"open flightmaps OFMX (Zyklus {CYCLE})",
           "license": "open flightmaps, aeronautical data under a public license", "freq": freq}
    OUT.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"geschrieben: {OUT.name} ({OUT.stat().st_size} Bytes, {len(freq)} Plätze)", file=sys.stderr)


if __name__ == "__main__":
    build()
