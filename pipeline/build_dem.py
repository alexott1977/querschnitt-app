#!/usr/bin/env python3
"""Baut das Höhenmodell (DEM) für die Querschnitt-App aus Copernicus DEM GLO-30.

Quelle: Copernicus DEM GLO-30 (ca. 30 m), frei auf dem öffentlichen AWS-Bucket
copernicus-dem-30m. Zwei Raster:
  grob  (0,0025°, ca. 280 m): ganzer Ausschnitt 43-49 N, 4-18 E
  fein  (0,001°, ca. 110 m): Alpenkern 45,5-48,5 N, 5,5-13,5 E
Die App nimmt im Alpenkern das feine Raster und sonst das grobe.

Ausgabe (Standard: web/dem/):
  manifest.json      Format, Quellenhinweis, Erstellungszeit, Gitter beider Raster
  dem.bin.gz         grobes Raster
  dem_fine.bin.gz    feines Raster
Die Rasterdateien sind int16 little endian, gzip-komprimiert, Zeilen Süd -> Nord,
Spalten West -> Ost, Kodierung "delta-x": je Zeile die Differenz zur linken Zelle.

Ins Repo committen (web/dem/ ist nicht gitignored). Neu bauen nur, wenn sich Ausschnitt
oder Auflösung ändern. Braucht rasterio (lokal, nicht im Pages-Build).

Beispiel:
  python pipeline/build_dem.py --out web/dem
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import time
from datetime import datetime, timezone

import numpy as np
import rasterio
from rasterio.merge import merge

BUCKET = "https://copernicus-dem-30m.s3.eu-central-1.amazonaws.com"
SOURCE = (
    "Copernicus DEM GLO-30, © DLR e.V. 2010-2014 und © Airbus Defence and Space GmbH 2014-2018, "
    "bereitgestellt unter COPERNICUS by the European Union and ESA; alle Rechte vorbehalten"
)
NODATA = -32768

# (Name, Süd, Nord, West, Ost, Auflösung in Grad)
RASTERS = [
    ("coarse", 43.0, 49.0, 4.0, 18.0, 0.0025),
    ("fine", 45.5, 48.5, 5.5, 13.5, 0.001),
]


def tile_key(lat: int, lon: int) -> str:
    ns = "N" if lat >= 0 else "S"
    ew = "E" if lon >= 0 else "W"
    name = f"Copernicus_DSM_COG_10_{ns}{abs(lat):02d}_00_{ew}{abs(lon):03d}_00_DEM"
    return f"{name}/{name}.tif"


def open_tile(lat: int, lon: int, tries: int = 4):
    url = f"/vsicurl/{BUCKET}/{tile_key(lat, lon)}"
    for attempt in range(tries):
        try:
            return rasterio.open(url)
        except rasterio.errors.RasterioIOError as err:
            # Fehlende Kacheln (Meer) und vorübergehende S3-Fehler sehen gleich aus: mehrfach versuchen
            print(f"  N{lat} E{lon}: Versuch {attempt + 1} fehlgeschlagen ({err})")
            time.sleep(3 * (attempt + 1))
    return None  # Kachel fehlt: dort ist Meer oder keine Daten


def build_raster(s: float, n: float, w: float, e: float, res: float):
    tiles = []
    for lat in range(math.floor(s), math.ceil(n)):
        for lon in range(math.floor(w), math.ceil(e)):
            ds = open_tile(lat, lon)
            if ds is None:
                print(f"  Kachel fehlt (Meer/keine Daten): N{lat} E{lon}")
                continue
            tiles.append(ds)
    print(f"  {len(tiles)} Kacheln geöffnet")
    if not tiles:
        raise RuntimeError("Keine Kachel erreichbar. Netzwerk oder S3 prüfen und erneut starten.")
    for attempt in range(3):
        try:
            mosaic, _ = merge(tiles, bounds=(w, s, e, n), res=(res, res), nodata=NODATA, dtype="int16", method="first")
            break
        except rasterio.errors.RasterioIOError as err:
            print(f"  Zusammenfügen fehlgeschlagen, Versuch {attempt + 1} ({err})")
            if attempt == 2:
                raise
            time.sleep(10)
    for ds in tiles:
        ds.close()
    arr = mosaic[0]
    # Fehlende Kacheln und Meer: 0 m (Copernicus liefert über Meer 0)
    arr = np.where(arr == NODATA, 0, arr).astype(np.int16)
    # Raster-Zeile 0 liegt im Norden; App erwartet Süd -> Nord
    return np.flipud(arr)


def encode_delta(arr: np.ndarray) -> np.ndarray:
    d = arr.astype(np.int32)
    d[:, 1:] = arr[:, 1:].astype(np.int32) - arr[:, :-1].astype(np.int32)
    assert d.min() >= -32767 and d.max() <= 32767
    return d.astype("<i2")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="web/dem")
    ap.add_argument("--only", choices=["coarse", "fine"], help="nur dieses Raster neu bauen, das andere bleibt im Manifest")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
    os.environ.setdefault("CPL_VSIL_CURL_ALLOWED_EXTENSIONS", ".tif")
    os.environ.setdefault("AWS_NO_SIGN_REQUEST", "YES")
    # S3 liefert gelegentlich einen Fehler; GDAL soll es wiederholen
    os.environ.setdefault("GDAL_HTTP_MAX_RETRY", "8")
    os.environ.setdefault("GDAL_HTTP_RETRY_DELAY", "5")

    manifest_path = os.path.join(args.out, "manifest.json")
    old = {}
    if args.only and os.path.exists(manifest_path):
        with open(manifest_path, encoding="utf-8") as f:
            old = json.load(f)
    manifest = {
        "format": "querschnitt-dem/2",
        "source": SOURCE,
        "built": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "encoding": "delta-x",
        "dtype": "int16",
        "nodata": NODATA,
    }
    if args.only:
        for k in ("coarse", "fine"):
            if k != args.only and k in old:
                manifest[k] = old[k]
    for name, s, n, w, e, res in RASTERS:
        if args.only and name != args.only:
            continue
        print(f"Raster {name}: {s}-{n} N, {w}-{e} E, {res}°")
        arr = build_raster(s, n, w, e, res)
        nlat, nlon = arr.shape
        fname = "dem.bin.gz" if name == "coarse" else "dem_fine.bin.gz"
        with gzip.open(os.path.join(args.out, fname), "wb", compresslevel=9) as f:
            f.write(encode_delta(arr).tobytes())
        manifest[name] = {
            "file": fname,
            # Gitterpunkt i liegt in der Mitte der Zelle
            "lat0": s + res / 2,
            "lon0": w + res / 2,
            "dlat": res,
            "dlon": res,
            "nlat": int(nlat),
            "nlon": int(nlon),
        }
        size = os.path.getsize(os.path.join(args.out, fname))
        print(f"  {nlat} x {nlon} Punkte, {fname} {size / 1e6:.1f} MB, Höhe {arr.min()}..{arr.max()} m")

    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    print("fertig")


if __name__ == "__main__":
    main()
