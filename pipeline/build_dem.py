#!/usr/bin/env python3
"""Baut das Höhenmodell (DEM) für die Querschnitt-App aus Copernicus DEM GLO-30.

Quelle: Copernicus DEM GLO-30 (ca. 30 m), frei auf dem öffentlichen AWS-Bucket
copernicus-dem-30m. Der Ausschnitt wird auf ein Raster von 0,0025° (ca. 280 m Nord-Süd,
ca. 190 m Ost-West auf 46° N) reduziert. Das ist die Gelände-Auflösung für Profil und 3D-Ansicht.

Ausgabe (Standard: web/dem/):
  dem.bin.gz     Höhen in m, int16 little endian, gzip; Zeilen Süd -> Nord, Spalten West -> Ost.
                 Kodierung "delta-x": je Zeile die Differenz zur linken Zelle (erste Spalte absolut)
  manifest.json  Gitter (lat0/lon0 = Mittelpunkt der ersten Zelle), Nodata, Quellenhinweis

Das Ergebnis wird ins Repo committed (web/dem/ ist nicht gitignored), damit der Pages-Build
es nicht jedes Mal neu laden muss. Neu bauen nur, wenn sich Ausschnitt oder Auflösung ändern.

Beispiel:
  python pipeline/build_dem.py --out web/dem
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import os
from datetime import datetime, timezone

import numpy as np
import rasterio
from rasterio.merge import merge

# Ausschnitt: muss den Datenpaket-Ausschnitt (ICON-D2, Alpenraum) abdecken
LAT_MIN, LAT_MAX = 43.0, 49.0
LON_MIN, LON_MAX = 4.0, 18.0
RES_DEG = 0.0025  # 1/400 Grad

BUCKET = "https://copernicus-dem-30m.s3.eu-central-1.amazonaws.com"
SOURCE = (
    "Copernicus DEM GLO-30, © DLR e.V. 2010-2014 und © Airbus Defence and Space GmbH 2014-2018, "
    "bereitgestellt unter COPERNICUS by the European Union and ESA; alle Rechte vorbehalten"
)
NODATA = -32768


def tile_key(lat: int, lon: int) -> str:
    ns = "N" if lat >= 0 else "S"
    ew = "E" if lon >= 0 else "W"
    name = f"Copernicus_DSM_COG_10_{ns}{abs(lat):02d}_00_{ew}{abs(lon):03d}_00_DEM"
    return f"{name}/{name}.tif"


def open_tile(lat: int, lon: int):
    url = f"/vsicurl/{BUCKET}/{tile_key(lat, lon)}"
    try:
        return rasterio.open(url)
    except rasterio.errors.RasterioIOError:
        return None  # Kachel fehlt: dort ist Meer oder keine Daten


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="web/dem")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
    os.environ.setdefault("CPL_VSIL_CURL_ALLOWED_EXTENSIONS", ".tif")
    os.environ.setdefault("AWS_NO_SIGN_REQUEST", "YES")

    tiles = []
    for lat in range(math.floor(LAT_MIN), math.ceil(LAT_MAX)):
        for lon in range(math.floor(LON_MIN), math.ceil(LON_MAX)):
            ds = open_tile(lat, lon)
            if ds is None:
                print(f"  Kachel fehlt (Meer/keine Daten): N{lat} E{lon}")
                continue
            tiles.append(ds)
    print(f"{len(tiles)} Kacheln geöffnet")

    # Mosaik auf das Zielraster; die Ränder liegen auf den Zell-Kanten
    bounds = (LON_MIN, LAT_MIN, LON_MAX, LAT_MAX)
    mosaic, transform = merge(
        tiles, bounds=bounds, res=(RES_DEG, RES_DEG), nodata=NODATA, dtype="int16", method="first"
    )
    for ds in tiles:
        ds.close()
    arr = mosaic[0]
    # Fehlende Kacheln und Meer: 0 m (Copernicus liefert über Meer 0)
    arr = np.where(arr == NODATA, 0, arr).astype(np.int16)
    # Zeilen von Süd nach Nord drehen (Raster-Zeile 0 ist im Norden)
    arr = np.flipud(arr)

    nlat, nlon = arr.shape
    # Gitterpunkt i liegt in der Mitte der Zelle: lat0 = LAT_MIN + RES/2
    manifest = {
        "format": "querschnitt-dem/1",
        "source": SOURCE,
        "built": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "lat0": LAT_MIN + RES_DEG / 2,
        "lon0": LON_MIN + RES_DEG / 2,
        "dlat": RES_DEG,
        "dlon": RES_DEG,
        "nlat": int(nlat),
        "nlon": int(nlon),
        "nodata": NODATA,
        "dtype": "int16",
    }
    # Speicherung als Differenz zur linken Nachbarzelle je Zeile: die Werte bleiben klein und gzip wird viel kleiner
    delta = arr.astype(np.int32)
    delta[:, 1:] = arr[:, 1:].astype(np.int32) - arr[:, :-1].astype(np.int32)
    assert delta.min() >= -32767 and delta.max() <= 32767
    manifest["encoding"] = "delta-x"
    with gzip.open(os.path.join(args.out, "dem.bin.gz"), "wb", compresslevel=9) as f:
        f.write(delta.astype("<i2").tobytes())
    with open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    size = os.path.getsize(os.path.join(args.out, "dem.bin.gz"))
    print(f"fertig: {nlat} x {nlon} Punkte, dem.bin.gz {size / 1e6:.1f} MB, Höhe {arr.min()}..{arr.max()} m")


if __name__ == "__main__":
    main()
