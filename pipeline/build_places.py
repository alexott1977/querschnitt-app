#!/usr/bin/env python3
"""Baut web/places.json: Städte und Orte für die Beschriftung im Querschnitt und in der 3D-Ansicht.

Quelle: GeoNames cities1000 (alle Orte ab 1000 Einwohnern weltweit), Lizenz CC BY 4.0.
Attribution: "Orte: GeoNames (CC BY 4.0)" steht im Impressum der App.
Gefiltert auf den Ausschnitt des Datenpakets (43-49 N, 4-18 E) und auf Orte ab MIN_POP Einwohnern.

Beispiel:
  python pipeline/build_places.py --out web
"""
from __future__ import annotations

import argparse
import io
import json
import os
import urllib.request
import zipfile

SRC = "https://download.geonames.org/export/dump/cities1000.zip"
LAT_MIN, LAT_MAX = 43.0, 49.0
LON_MIN, LON_MAX = 4.0, 18.0
# Niedrige Schwelle, damit auch kleinere Orte neben der Strecke beschriftet werden
MIN_POP = 1000


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="web")
    ap.add_argument("--min-pop", type=int, default=MIN_POP)
    args = ap.parse_args()

    req = urllib.request.Request(SRC, headers={"User-Agent": "querschnitt-build/1.0"})
    with urllib.request.urlopen(req, timeout=300) as r:
        raw = r.read()
    zf = zipfile.ZipFile(io.BytesIO(raw))
    txt = zf.read("cities1000.txt").decode("utf-8")

    out = []
    for line in txt.splitlines():
        c = line.split("\t")
        if len(c) < 15:
            continue
        fclass = c[6]            # 'P' = Ort
        if fclass != "P":
            continue
        try:
            lat, lon = float(c[4]), float(c[5])
            pop = int(c[14] or 0)
        except ValueError:
            continue
        if not (LAT_MIN <= lat <= LAT_MAX and LON_MIN <= lon <= LON_MAX):
            continue
        if pop < args.min_pop:
            continue
        name = c[1] or c[2]      # Name, sonst ASCII-Name
        if not name:
            continue
        out.append({"name": name, "lat": round(lat, 5), "lon": round(lon, 5), "pop": pop})

    out.sort(key=lambda o: -o["pop"])
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "places.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print(f"{len(out)} Orte geschrieben (ab {args.min_pop} Einwohnern)")


if __name__ == "__main__":
    main()
