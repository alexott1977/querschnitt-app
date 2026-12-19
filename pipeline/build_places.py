#!/usr/bin/env python3
"""Baut web/places.json: Städte und Orte für die Beschriftung in der 3D-Ansicht.

Quelle: Natural Earth, Populated Places (ne_10m_populated_places_simple), gemeinfrei (Public Domain).
Gefiltert auf den Ausschnitt des Datenpakets (43-49 N, 4-18 E) und auf Orte ab MIN_POP Einwohnern.

Beispiel:
  python pipeline/build_places.py --out web
"""
from __future__ import annotations

import argparse
import json
import os
import urllib.request

SRC = ("https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/"
       "ne_10m_populated_places_simple.geojson")
LAT_MIN, LAT_MAX = 43.0, 49.0
LON_MIN, LON_MAX = 4.0, 18.0
MIN_POP = 10000


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="web")
    args = ap.parse_args()
    with urllib.request.urlopen(SRC, timeout=300) as r:
        data = json.load(r)
    out = []
    for f in data["features"]:
        p = f["properties"]
        lat, lon = p.get("latitude"), p.get("longitude")
        if lat is None or lon is None:
            continue
        pop = p.get("pop_max") or 0
        if not (LAT_MIN <= lat <= LAT_MAX and LON_MIN <= lon <= LON_MAX):
            continue
        if pop < MIN_POP:
            continue
        name = p.get("name") or p.get("nameascii")
        if not name:
            continue
        out.append({"name": name, "lat": round(lat, 5), "lon": round(lon, 5), "pop": int(pop)})
    out.sort(key=lambda o: -o["pop"])
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "places.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print(f"{len(out)} Orte geschrieben")


if __name__ == "__main__":
    main()
