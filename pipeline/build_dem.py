#!/usr/bin/env python3
"""Baut das Höhenmodell (DEM) für die Querschnitt-App aus Copernicus DEM GLO-30.

Ausschnitt: DACH und Norditalien, 43,5-55,5 N und 5,5-17,5 E. Drei Stufen:

  uebersicht  0,0025°  x 0,003125°  (ca. 278 x 237 m)  eine Datei über den ganzen Ausschnitt
              Liegt immer im Arbeitsspeicher. Daraus kommen Geländehöhe, Übersicht und die
              3D-Sicht abseits der Strecke.
  flaeche     0,001°   x 0,00125°   (ca. 111 x  95 m)  Blöcke von 1°, überall
  gebirge     0,00025° x 0,0003125° (ca.  28 x  24 m)  Blöcke von 0,25°, nur im Gebirge

Flächen- und Gebirgsblöcke werden einmalig auf das Gerät geladen und bleiben dort, bis der
Anwender sie löscht. Aus ihnen baut die App den Geländestreifen entlang der Strecke. Sie
liegen in IndexedDB gepackt und werden erst beim Gebrauch ausgepackt; alle zusammen
ausgepackt wäre der Arbeitsspeicher zu klein.

Gebirge heißt: im Block von 0,25° liegen zwischen dem 2. und dem 99,5. Hundertstel der
Höhen mindestens --relief Meter. Die Maske kommt aus GLO-90; das reicht zum Einteilen und
ist in einer Minute gelesen.

Die gröberen Stufen entstehen aus der feinsten durch das Maximum je Feld, nicht durch
Herausgreifen einzelner Punkte: sonst fehlen Grate und Gipfel zwischen zwei Punkten, und
das Gelände erschiene niedriger als es ist. Dieselbe Regel gilt in der App für den
Geländestreifen.

Ausgabe (Standard: web/dem/):
  manifest.json            Format, Quelle, Zeit, Gitter und Liste aller Blöcke
  uebersicht.bin.gz        Übersichtsraster
  f/N47_00E011_00.bin.gz   Flächenblöcke (1°)
  g/N47_25E011_00.bin.gz   Gebirgsblöcke (0,25°)
Alle Raster sind int16 little endian, gzip, Zeilen Süd -> Nord, Spalten West -> Ost,
Kodierung "delta-x": je Zeile die Differenz zur linken Zelle.

Quelle: Copernicus DEM GLO-30 und GLO-90, frei auf den öffentlichen AWS-Buckets.
Braucht rasterio. Jede Gradkachel wird genau einmal gelesen; der ganze Lauf dauert rund
eine Stunde. Nur neu bauen, wenn sich Ausschnitt, Auflösung oder Gebirgsschwelle ändern.

Beispiel:
  python pipeline/build_dem.py --out web/dem
  python pipeline/build_dem.py --nur-maske          # nur zeigen, was Gebirge wäre
  python pipeline/build_dem.py --out web/dem --weiter   # abgebrochenen Lauf fortsetzen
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

BUCKET_30 = "https://copernicus-dem-30m.s3.eu-central-1.amazonaws.com"
BUCKET_90 = "https://copernicus-dem-90m.s3.eu-central-1.amazonaws.com"
SOURCE = (
    "Copernicus DEM GLO-30, © DLR e.V. 2010-2014 und © Airbus Defence and Space GmbH 2014-2018, "
    "bereitgestellt unter COPERNICUS by the European Union and ESA; alle Rechte vorbehalten"
)
NODATA = -32768

# Ausschnitt: Deutschland, Österreich, Schweiz und Norditalien
S, N, W, E = 43.5, 55.5, 5.5, 17.5

# Feinste Stufe. Die beiden gröberen sind ganzzahlige Vielfache davon, damit die Gitter
# aufeinander liegen und das Maximum je Feld ohne Zwischenrechnung gebildet werden kann.
D_LAT, D_LON = 0.00025, 0.0003125
POOL_FLAECHE = 4         # 0,001°   x 0,00125°
POOL_UEBER = 10          # 0,0025°  x 0,003125°
BLOCK_GEBIRGE = 0.25     # Kantenlänge der Gebirgsblöcke in Grad
MASKE_RES = 0.0025       # Auflösung, in der die Gebirgsmaske gerechnet wird


def key30(lat: int, lon: int) -> str:
    n = f"Copernicus_DSM_COG_10_N{lat:02d}_00_E{lon:03d}_00_DEM"
    return f"{n}/{n}.tif"


def key90(lat: int, lon: int) -> str:
    n = f"Copernicus_DSM_COG_30_N{lat:02d}_00_E{lon:03d}_00_DEM"
    return f"{n}/{n}.tif"


def lies(bucket: str, keyfn, lat: int, lon: int, s: float, n: float, w: float, e: float,
         dlat: float, dlon: float, tries: int = 4):
    """Ausschnitt einer Gradkachel in das gewünschte Raster. None: Kachel fehlt (Meer)."""
    url = f"/vsicurl/{bucket}/{keyfn(lat, lon)}"
    ds = None
    for versuch in range(tries):
        try:
            ds = rasterio.open(url)
            break
        except rasterio.errors.RasterioIOError:
            # Fehlende Kacheln (Meer) und vorübergehende S3-Fehler sehen gleich aus
            if versuch == tries - 1:
                return None
            time.sleep(3 * (versuch + 1))
    try:
        mosaic, _ = merge([ds], bounds=(w, s, e, n), res=(dlon, dlat), nodata=NODATA,
                          dtype="int16", method="first")
    finally:
        ds.close()
    arr = np.where(mosaic[0] == NODATA, 0, mosaic[0]).astype(np.int16)
    return np.flipud(arr)   # Zeile 0 soll im Süden liegen


def hoechstes(arr: np.ndarray, pool: int) -> np.ndarray:
    """Gröberes Raster: je Feld der höchste Punkt, damit kein Gipfel verloren geht."""
    nl, nc = arr.shape[0] // pool, arr.shape[1] // pool
    return arr[:nl * pool, :nc * pool].reshape(nl, pool, nc, pool).max(axis=(1, 3))


def encode_delta(arr: np.ndarray) -> bytes:
    d = arr.astype(np.int32)
    d[:, 1:] = arr[:, 1:].astype(np.int32) - arr[:, :-1].astype(np.int32)
    assert d.min() >= -32767 and d.max() <= 32767, "Höhensprung passt nicht in int16"
    return d.astype("<i2").tobytes()


def schreibe(pfad: str, arr: np.ndarray) -> int:
    os.makedirs(os.path.dirname(pfad), exist_ok=True)
    with gzip.open(pfad, "wb", compresslevel=9) as f:
        f.write(encode_delta(arr))
    return os.path.getsize(pfad)


def gitter(lat0: float, lon0: float, dlat: float, dlon: float, arr: np.ndarray) -> dict:
    return {"lat0": round(lat0 + dlat / 2, 9), "lon0": round(lon0 + dlon / 2, 9),
            "dlat": dlat, "dlon": dlon, "nlat": int(arr.shape[0]), "nlon": int(arr.shape[1])}


def baue_maske(relief_m: int):
    """Gebirgsmaske aus GLO-90, je Block von BLOCK_GEBIRGE."""
    nlat = int(round((N - S) / MASKE_RES))
    nlon = int(round((E - W) / MASKE_RES))
    hoehe = np.zeros((nlat, nlon), np.int16)
    t0 = time.time()
    for lat in range(math.floor(S), math.ceil(N)):
        for lon in range(math.floor(W), math.ceil(E)):
            s, n = max(S, lat), min(N, lat + 1)
            w, e = max(W, lon), min(E, lon + 1)
            if n <= s or e <= w:
                continue
            a = lies(BUCKET_90, key90, lat, lon, s, n, w, e, MASKE_RES, MASKE_RES)
            if a is None:
                continue
            r0 = int(round((s - S) / MASKE_RES))
            c0 = int(round((w - W) / MASKE_RES))
            hoehe[r0:r0 + a.shape[0], c0:c0 + a.shape[1]] = a
        print(f"  Maske: Breite {lat} fertig ({time.time() - t0:.0f} s)", flush=True)
    pb = int(round(BLOCK_GEBIRGE / MASKE_RES))
    nb_lat, nb_lon = nlat // pb, nlon // pb
    relief = np.zeros((nb_lat, nb_lon), np.int32)
    for i in range(nb_lat):
        for j in range(nb_lon):
            b = hoehe[i * pb:(i + 1) * pb, j * pb:(j + 1) * pb]
            relief[i, j] = int(np.percentile(b, 99.5) - np.percentile(b, 2))
    return relief >= relief_m, relief


def zeige_maske(maske: np.ndarray) -> None:
    print("Gebirgsmaske (# = Gebirge), je Zeile ein halbes Grad, von Nord nach Süd:")
    for i in range(maske.shape[0] - 1, -1, -2):
        lat = S + i * BLOCK_GEBIRGE
        print(f"  {lat:5.1f}N " + "".join("#" if maske[i, j] else "." for j in range(maske.shape[1])))
    print(f"  Gebirgsblöcke: {int(maske.sum())} von {maske.size}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="web/dem")
    ap.add_argument("--relief", type=int, default=500,
                    help="ab wie viel Höhenunterschied (m) je Block von 0,25° als Gebirge gilt")
    ap.add_argument("--nur-maske", action="store_true", help="nur die Maske rechnen und zeigen")
    ap.add_argument("--weiter", action="store_true",
                    help="schon gebaute Blöcke behalten und nur die fehlenden bauen")
    args = ap.parse_args()

    os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
    os.environ.setdefault("CPL_VSIL_CURL_ALLOWED_EXTENSIONS", ".tif")
    os.environ.setdefault("AWS_NO_SIGN_REQUEST", "YES")
    os.environ.setdefault("GDAL_HTTP_MAX_RETRY", "8")
    os.environ.setdefault("GDAL_HTTP_RETRY_DELAY", "5")

    print(f"Ausschnitt {S}-{N} N, {W}-{E} E; Gebirge ab {args.relief} m Höhenunterschied je 0,25°")
    maske, _ = baue_maske(args.relief)
    zeige_maske(maske)
    if args.nur_maske:
        return
    os.makedirs(args.out, exist_ok=True)

    # Übersicht über den ganzen Ausschnitt, zeilenweise aus den Gradkacheln zusammengesetzt
    nlat_u = int(round((N - S) / (D_LAT * POOL_UEBER)))
    nlon_u = int(round((E - W) / (D_LON * POOL_UEBER)))
    ueber = np.zeros((nlat_u, nlon_u), np.int16)

    flaeche, gebirge = [], []
    sum_f = sum_g = 0
    t0 = time.time()
    for lat in range(math.floor(S), math.ceil(N)):
        for lon in range(math.floor(W), math.ceil(E)):
            s, n = max(S, lat), min(N, lat + 1)
            w, e = max(W, lon), min(E, lon + 1)
            if n <= s or e <= w:
                continue
            name = f"N{s:05.2f}E{w:06.2f}".replace(".", "_")
            pfad_f = os.path.join(args.out, "f", f"{name}.bin.gz")
            # Gebirgsblöcke dieser Gradkachel
            teile = []
            for bi in range(int(round((n - s) / BLOCK_GEBIRGE))):
                for bj in range(int(round((e - w) / BLOCK_GEBIRGE))):
                    bs, bw = s + bi * BLOCK_GEBIRGE, w + bj * BLOCK_GEBIRGE
                    mi = int(round((bs - S) / BLOCK_GEBIRGE))
                    mj = int(round((bw - W) / BLOCK_GEBIRGE))
                    if maske[mi, mj]:
                        teile.append((bi, bj, bs, bw))
            fertig = args.weiter and os.path.exists(pfad_f) and all(
                os.path.exists(os.path.join(args.out, "g",
                               f"N{bs:05.2f}E{bw:06.2f}".replace(".", "_") + ".bin.gz"))
                for _, _, bs, bw in teile)
            if not fertig:
                fein = lies(BUCKET_30, key30, lat, lon, s, n, w, e, D_LAT, D_LON)
                if fein is None:
                    continue        # reines Meer: kein Block
                for bi, bj, bs, bw in teile:
                    pb_lat = int(round(BLOCK_GEBIRGE / D_LAT))
                    pb_lon = int(round(BLOCK_GEBIRGE / D_LON))
                    teil = fein[bi * pb_lat:(bi + 1) * pb_lat, bj * pb_lon:(bj + 1) * pb_lon]
                    gname = f"N{bs:05.2f}E{bw:06.2f}".replace(".", "_")
                    groesse = schreibe(os.path.join(args.out, "g", f"{gname}.bin.gz"), teil)
                    sum_g += groesse
                    gebirge.append({"file": f"g/{gname}.bin.gz", "bytes": groesse,
                                    **gitter(bs, bw, D_LAT, D_LON, teil)})
                grob = hoechstes(fein, POOL_FLAECHE)
                groesse = schreibe(pfad_f, grob)
                sum_f += groesse
                flaeche.append({"file": f"f/{name}.bin.gz", "bytes": groesse,
                                **gitter(s, w, D_LAT * POOL_FLAECHE, D_LON * POOL_FLAECHE, grob)})
                u = hoechstes(fein, POOL_UEBER)
                r0 = int(round((s - S) / (D_LAT * POOL_UEBER)))
                c0 = int(round((w - W) / (D_LON * POOL_UEBER)))
                ueber[r0:r0 + u.shape[0], c0:c0 + u.shape[1]] = u
                del fein
        print(f"  Breite {lat} fertig: {len(flaeche)} Flächen- und {len(gebirge)} Gebirgsblöcke, "
              f"{(sum_f + sum_g) / 1e6:.0f} MB ({time.time() - t0:.0f} s)", flush=True)

    sum_u = schreibe(os.path.join(args.out, "uebersicht.bin.gz"), ueber)
    manifest = {
        "format": "querschnitt-dem/3",
        "source": SOURCE,
        "built": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "encoding": "delta-x",
        "dtype": "int16",
        "nodata": NODATA,
        "region": {"s": S, "n": N, "w": W, "e": E},
        "relief_m": args.relief,
        "uebersicht": {"file": "uebersicht.bin.gz", "bytes": sum_u,
                       **gitter(S, W, D_LAT * POOL_UEBER, D_LON * POOL_UEBER, ueber)},
        "flaeche": flaeche,
        "gebirge": gebirge,
        "bytes_flaeche": sum_f,
        "bytes_gebirge": sum_g,
        "bytes_gesamt": sum_u + sum_f + sum_g,
    }
    with open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    print(f"uebersicht.bin.gz {sum_u / 1e6:.1f} MB, {nlat_u} x {nlon_u} Punkte, "
          f"Höhe {ueber.min()}..{ueber.max()} m")
    print(f"Fläche  {len(flaeche):4d} Blöcke {sum_f / 1e6:6.1f} MB")
    print(f"Gebirge {len(gebirge):4d} Blöcke {sum_g / 1e6:6.1f} MB")
    print(f"fertig, zusammen {manifest['bytes_gesamt'] / 1e6:.0f} MB")


if __name__ == "__main__":
    main()
