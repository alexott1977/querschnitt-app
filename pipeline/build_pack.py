#!/usr/bin/env python3
"""Baut das Offline-Datenpaket fuer die Querschnitt-App.

Quelle: DWD Open Data, ICON-D2 (2,2 km), Alpenraum.
Ausgabe (Standard: web/data/):
  manifest.json   Metadaten, Gitter, Feld-Index, Wertebereiche
  pack-<Zeit>.bin.gz  Felder (u16 oder u8, little endian), gzip-komprimiert; Name steht in manifest.json unter "pack"
  pack.bin.gz     dieselbe Datei für ältere App-Versionen
  airports.json   Flugplaetze im Kartenausschnitt (OurAirports, Public Domain)

Gitter:
  grob (0,05 deg, ca. 5,5 km): Druckflaechen, Vertikalwind, Wolken
  fein (0,025 deg, ca. 2,8 km): Gelaende (TERRAIN) und Hangaufwind (HANG)

Felder:
  Motorflug:  U, V, T, RH auf Druckflaechen; HSURF (Gelaende, grob)
  Segelflug:  W (Vertikalwind) auf Hoehen ueber MSL; HBAS, HTOP (Wolkenbasis/-top), CLCT (Bewoelkung)
  Wolken:     CLC (Bedeckung) und QC (Wolkenwasser, fuer Vereisung) auf Hoehen ueber MSL, aus den Modellebenen
  Gleitschirm: HANG = Wind (U, V) entlang des Gelaendes (Hangaufwind-Schaetzung, m/s)

Beispiel:
  python build_pack.py --out ../web/data
  python build_pack.py --out ../web/data --steps 0,3 --levels 85000,70000   (Schnelltest)
"""
from __future__ import annotations

import argparse
import csv
import gzip
import html
import io
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import unquote

import cfgrib
import numpy as np
import requests
from scipy.spatial import cKDTree

try:  # Firmen-Proxys mit eigener Root-CA: Windows-/System-Zertifikatsspeicher nutzen
    import truststore

    truststore.inject_into_ssl()
except ImportError:
    pass

BASE = "https://opendata.dwd.de/weather/nwp/v1/m/icon-d2/p"
BASE_EU = "https://opendata.dwd.de/weather/nwp/v1/m/icon-eu/p"
AIRPORTS_URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
FREQ_URL = "https://davidmegginson.github.io/ourairports-data/airport-frequencies.csv"
# Anzeige-Reihenfolge der Sprechfunk-Frequenzen (VFR/GA); Rohtyp -> (Rang, Anzeigekürzel)
FREQ_RANK = {
    "TWR": (0, "TWR"), "AFIS": (1, "AFIS"), "INFORMATION": (2, "INFO"), "INFO": (2, "INFO"),
    "A/D": (3, "A/D"), "CTAF": (4, "CTAF"), "RDO": (5, "RADIO"), "RADIO": (5, "RADIO"),
    "UNIC": (6, "UNICOM"), "UNICOM": (6, "UNICOM"), "APP": (7, "APP"), "GND": (8, "GND"),
    "ATIS": (9, "ATIS"),
}
USER_AGENT = "querschnitt-offline-build/0.1"
FORMAT = "querschnitt-pack/5"

# Kartenausschnitt: Alpen plus Rand
LAT0, LAT1 = 43.0, 49.0
LON0, LON1 = 4.0, 18.0

# ---------- Gebiete ----------
# Drei Pakete mit gleichem Aufbau; die App laesst waehlen. Der Zuschnitt ist unsere Wahl,
# nicht die Grenze des Modells: ICON-D2 reicht ausgemessen von 43,04 bis 58,16 Grad Nord und
# von -4,16 bis 20,54 Grad Ost (542 040 Punkte, 2,3 km). Das alte Paket nutzte davon nur einen
# Teil. "alpen" bleibt deshalb unveraendert dort liegen, wo es liegt: aeltere Staende der App
# holen ihr Paket weiter unter data/, ohne etwas von den anderen zu wissen.
#
# "eu" mischt: ICON-D2, wo es das gibt, sonst ICON-EU (6,9 km). Gruberes Gitter, denn ICON-EU
# feiner abzutasten als seine eigene Maschenweite taeuscht Genauigkeit vor, die es nicht hat.
GEBIETE = {
    "alpen": {"name": "Alpen", "lat": (43.0, 49.0), "lon": (4.0, 18.0),
              "grob": 0.05, "fein": 0.025, "eu": False, "ordner": ""},
    "dach":  {"name": "D-A-CH", "lat": (43.0, 57.5), "lon": (0.0, 18.0),
              "grob": 0.05, "fein": 0.025, "eu": False, "ordner": "dach"},
    "eu":    {"name": "Europa", "lat": (35.0, 60.0), "lon": (-10.0, 30.0),
              "grob": 0.125, "fein": 0.0625, "eu": True, "ordner": "eu"},
}
DEFAULT_GEBIETE = "alpen,dach,eu"
# Ab dieser Entfernung zum naechsten ICON-D2-Punkt gilt eine Stelle als ausserhalb von ICON-D2.
# ICON-D2 hat 2,3 km Maschenweite, 4 km liegt also sicher ausserhalb, ohne Loecher zu reissen.
AUSSERHALB_D2_KM = 4.0

# Modellebenen: ICON-EU hat eine andere Einteilung als ICON-D2. Ausgemessen am 27.12.2026 ueber
# die mittleren HHL-Hoehen beider Modelle; mittlere Abweichung 73 m, groesste 215 m. Die groesste
# liegt ganz unten: ICON-D2 reicht bis 262 m hinab, ICON-EU nur bis 477 m. Bodennah ist ICON-EU
# also vertikal gruber — fuer Hochnebel und tiefe Bewoelkung draussen ist das eine echte Grenze.
# Die Hoehe jedes Punktes reist im Paket ohnehin als HHL mit, die Zuordnung waehlt nur die Ebene.
EU_EBENE = {20: 39, 21: 40, 22: 41, 23: 43, 24: 44, 25: 45, 26: 46, 27: 47, 28: 47, 29: 48,
            30: 49, 31: 50, 32: 51, 33: 52, 34: 52, 35: 53, 36: 54, 37: 54, 38: 55, 39: 56,
            40: 57, 41: 57, 42: 58, 43: 59, 44: 59, 45: 60, 46: 61, 47: 61, 48: 62, 49: 63,
            50: 63, 51: 64, 52: 65, 53: 65, 54: 66, 55: 67, 56: 68, 57: 68, 58: 69, 59: 70,
            60: 70, 61: 71, 62: 71, 63: 71, 64: 71, 65: 71, 66: 71}
# In ICON-EU gibt es diese Felder nicht; draussen bleiben sie leer, die App rechnet dann ohne sie.
OHNE_EU = {"HBAS_SC", "HTOP_SC"}

# Motorflug: Felder auf Druckflaechen. (interner Name, Ordnername bei DWD)
# GH: aus FI (Geopotential, m^2/s^2) -> geopotentielle Hoehe (m); echte Hoehe der Druckflaeche
PRESSURE_VARS = [("U", "U"), ("V", "V"), ("T", "T"), ("RH", "RELHUM"), ("GH", "FI")]
PRESSURE_UNITS = {"U": "m/s", "V": "m/s", "T": "K", "RH": "%", "GH": "m"}
G0 = 9.80665  # Normfallbeschleunigung: FI / G0 = geopotentielle Hoehe
DEFAULT_LEVELS = [100000, 95000, 85000, 70000, 60000, 50000, 40000, 30000, 25000]  # Pa
HANG_LEVELS = [85000, 70000]  # Wind fuer Hangaufwind (ca. 1,5 km und 3 km MSL)

# Segelflug: Vertikalwind auf Modellebenen, dann auf feste Hoehen umgerechnet
SOAR_MODEL_LEVELS = list(range(24, 67, 2))  # ICON-Modellebenen 24..66 (1 = oben, 66 = bodennah), bis ca. 6,4 km
HHL_LEVELS = list(range(20, 67))            # Hoehen der Ebenengrenzen (1 = oben)
HEIGHTS_M = list(range(500, 7001, 500))     # Hoehen ueber MSL im Paket
# Wolken je Hoehe: Bedeckung (%) und Wolkenwasser (g/kg) aus den Modellebenen; unten dichter wegen Nebel und Stratus
# Unter rund 1,7 km jede Ebene: mit jeder zweiten fehlte duenner Hochnebel (24.12.2026: an 5 % der Punkte)
CLOUD_MODEL_LEVELS = list(range(20, 46, 2)) + list(range(46, 66))
CLOUD_HEIGHTS_M = list(range(250, 4501, 250)) + list(range(5000, 7501, 500))
CLOUD_VARS = [("CLC", "CLC", "%", 1.0), ("QC", "QC", "g/kg", 1000.0)]  # (Name, DWD-Ordner, Einheit, Faktor)
# 2D-Felder: (interner Name, Ordnername bei DWD, Einheit)
SURFACE_VARS = [
    ("HBAS", "HBAS_SC", "m"), ("HTOP", "HTOP_SC", "m"), ("CLCT", "CLCT", "%"),
]

DEFAULT_STEPS = [0, 3, 6, 9, 12, 15, 18]  # Stunden ab Lauf (Druckflaechen, Wind, Segelflug)
# Stuendliche Bodenfelder: Wolkenschichten (tief, mittel, hoch), Niederschlag als Stundenmenge, Wetter und Wolkenuntergrenze
HOURLY_STEPS = list(range(0, 25))  # stündlich 0..24 h (ICON-D2 reicht für mindestens 24 h)
HOURLY_VARS = [("CLCL", "CLCL", "%"), ("CLCM", "CLCM", "%"), ("CLCH", "CLCH", "%"),
               ("RR", "TOT_PREC", "mm/h"),  # TOT_PREC ist Summe seit Lauf -> Differenz je Stunde
               ("HZERO", "HZEROCL", "m"),   # Hoehe der 0-Grad-Grenze (Frostgrenze) ueber MSL
               ("WW", "WW", "Code"),        # Wetter: WMO-Code (Regen, Schnee, Nebel, Gewitter)
               ("RH2M", "RELHUM_2M", "%"),  # relative Feuchte in 2 m: Nebel- und Dunstneigung
               ("CEIL", "CEILING", "m")]    # Untergrenze der tiefsten Schicht mit mehr als 50 % Bedeckung, ueber MSL
NEAREST_VARS = {"WW", "CEIL"}   # nicht mitteln, sondern den naechsten ICON-Punkt nehmen
OPTIONAL_VARS = {"WW", "CEIL"}  # fehlt bei manchen Schritten (WW beim Analysezeitpunkt); dann ohne dieses Feld
DEFAULT_STEP_DEG = 0.05   # Wettergitter, ca. 5,5 km (feiner als frueher 0,1°/11 km; gleiche DWD-Downloads)
FINE_STEP_DEG = 0.025     # feines Gitter fuer Gelaende und Hangaufwind, ca. 2,8 km


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", flush=True)


session = requests.Session()
session.headers["User-Agent"] = USER_AGENT


def get(url: str, retries: int = 3, timeout: float = 180) -> requests.Response:
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            r = session.get(url, timeout=timeout)
            if r.status_code == 404:
                raise FileNotFoundError(url)
            r.raise_for_status()
            return r
        except FileNotFoundError:
            raise
        except requests.RequestException as e:  # Netzwerkfehler: erneut versuchen
            last_error = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"Download fehlgeschlagen: {url}: {last_error}")


HREF = re.compile(r'href="([^"?]+)"')


def list_links(url: str) -> list[str]:
    """Eintraege eines DWD-Verzeichnislistings (Hrefs sind URL-kodiert, z. B. %3A fuer ':')."""
    html = get(url).text
    links = (unquote(h) for h in HREF.findall(html))
    return [h for h in links if not h.startswith("..") and h != "/"]


RUN_DIR = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})/$")


def find_latest_run(max_step: int, base: str = BASE) -> str:
    """Neuester Lauf, dessen letzter benoetigter Schritt bereits vorliegt.

    ICON-EU laeuft seltener als ICON-D2 (alle 6 statt alle 3 Stunden), sein neuester Lauf ist
    also in der Regel aelter. Beide Laufzeiten stehen im Manifest, damit man das sieht.
    """
    runs = sorted(
        (m.group(1) for h in list_links(f"{base}/T_2M/r/") if (m := RUN_DIR.match(h))),
        reverse=True,
    )
    needed = f"PT{max_step:03d}H00M.grib2"
    for run in runs[:6]:
        if needed in list_links(f"{base}/T_2M/r/{run}/s/"):
            return run
    raise RuntimeError(f"Kein vollstaendiger Lauf gefunden unter {base}")


def surface_url(var: str, run: str, step: int, base: str = BASE) -> str:
    return f"{base}/{var}/r/{run}/s/PT{step:03d}H00M.grib2"


def level_url(var: str, run: str, level_pa: int, step: int, base: str = BASE) -> str:
    return f"{base}/{var}/lvt1/100/lv1/{level_pa}/r/{run}/s/PT{step:03d}H00M.grib2"


def model_level_url(var: str, run: str, k: int, step: int, base: str = BASE) -> str:
    return f"{base}/{var}/lvt1/150/lv1/{k}/r/{run}/s/PT{step:03d}H00M.grib2"


def fetch_grib(url: str, retries: int = 3) -> bytes:
    """GRIB2-Datei laden; unvollstaendige Downloads (fehlender Anfang/Ende) werden wiederholt."""
    for attempt in range(retries):
        r = get(url)
        data = r.content
        expected = r.headers.get("Content-Length")
        if data[:4] == b"GRIB" and data[-4:] == b"7777" and (expected is None or int(expected) == len(data)):
            return data
        log(f"  unvollstaendige Datei, neuer Versuch ({attempt + 1}/{retries}): {url}")
        time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"Ungueltige GRIB-Datei: {url}")


# Dateien im Voraus und parallel laden: der Download ist der langsame Teil, dekodiert wird nacheinander
DOWNLOADS = 6
_pool = ThreadPoolExecutor(DOWNLOADS)
_waiting: dict[str, Future] = {}


def prefetch(urls) -> None:
    for url in urls:
        if url not in _waiting:
            _waiting[url] = _pool.submit(fetch_grib, url)


def take_grib(url: str) -> bytes:
    fut = _waiting.pop(url, None)
    return fut.result() if fut else fetch_grib(url)


def decode_grib(url: str, tmpdir: str) -> np.ndarray:
    """Laedt eine GRIB2-Datei und liefert die Werte als 1D-Array (ICON-Gitter)."""
    path = os.path.join(tmpdir, "field.grib2")
    with open(path, "wb") as f:
        f.write(take_grib(url))
    datasets = cfgrib.open_datasets(path, backend_kwargs={"indexpath": ""})
    try:
        ds = datasets[0]
        var = next(iter(ds.data_vars))
        values = np.asarray(ds[var].values, dtype=np.float64).ravel()
    finally:
        for d in datasets:
            d.close()
        os.remove(path)
    return values


def unit_xyz(lat_deg: np.ndarray, lon_deg: np.ndarray) -> np.ndarray:
    la, lo = np.radians(lat_deg), np.radians(lon_deg)
    return np.column_stack([np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)])


def make_weights(src_lat, src_lon, grid_lat, grid_lon, k: int = 4):
    """IDW-Gewichte: jeder Gitterpunkt bekommt die k naechsten ICON-Punkte."""
    tree = cKDTree(unit_xyz(src_lat, src_lon))
    la, lo = np.meshgrid(grid_lat, grid_lon, indexing="ij")
    dist, idx = tree.query(unit_xyz(la.ravel(), lo.ravel()), k=k)
    if k == 1:  # cKDTree liefert bei k=1 1D-Arrays; hier als (N, 1) halten
        dist, idx = dist[:, None], idx[:, None]
    w = 1.0 / np.maximum(dist, 1e-9)
    w = w / w.sum(axis=1, keepdims=True)
    return idx, w


def regrid(values: np.ndarray, idx: np.ndarray, w: np.ndarray) -> np.ndarray:
    """IDW ueber gueltige Nachbarn. Fehlende Werte (NaN) bleiben NaN."""
    v = values[idx]
    valid = np.isfinite(v)
    wsum = (w * valid).sum(axis=1)
    num = (np.where(valid, v, 0.0) * w).sum(axis=1)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(wsum > 0, num / wsum, np.nan)


def native_slope(src_lat: np.ndarray, src_lon: np.ndarray, h: np.ndarray, k: int = 8):
    """Hangneigung je ICON-Punkt (dh/dx, dh/dy in m/m) per Ausgleichsebene ueber k Nachbarn."""
    xyz = unit_xyz(src_lat, src_lon)
    _, nb = cKDTree(xyz).query(xyz, k=k)  # enthaelt den Punkt selbst
    m_per_deg = 111195.0
    dy = (src_lat[nb] - src_lat[:, None]) * m_per_deg
    dx = (src_lon[nb] - src_lon[:, None]) * m_per_deg * np.cos(np.radians(src_lat))[:, None]
    dh = h[nb] - h[:, None]
    a11 = (dx * dx).sum(1) + 1e-6
    a12 = (dx * dy).sum(1)
    a22 = (dy * dy).sum(1) + 1e-6
    b1 = (dx * dh).sum(1)
    b2 = (dy * dh).sum(1)
    det = a11 * a22 - a12 * a12 + 1e-9
    gx = (a22 * b1 - a12 * b2) / det
    gy = (a11 * b2 - a12 * b1) / det
    return gx, gy


def quantize(field: np.ndarray, dtype: str) -> tuple[np.ndarray, float, float]:
    """Wert -> Ganzzahl. u16: 0..65534 Werte, 65535 = kein Wert. u8: 0..254, 255 = kein Wert."""
    top, nan_code = (65534, 65535) if dtype == "u16" else (254, 255)
    missing = ~np.isfinite(field)
    valid = field[~missing]
    vmin = float(valid.min()) if valid.size else 0.0
    vmax = float(valid.max()) if valid.size else 0.0
    span = (vmax - vmin) or 1.0
    filled = np.where(missing, vmin, field)
    q = np.round((filled - vmin) / span * top).astype("<u2" if dtype == "u16" else "u1")
    q[missing] = nan_code
    return q, vmin, vmax


def heights_from_layers(w_layers: np.ndarray, z_layers: np.ndarray, hsurf: np.ndarray,
                        heights: list[int]) -> np.ndarray:
    """Vertikalwind (K x N, K von oben nach unten) auf feste Hoehen ueber MSL interpolieren.

    z_layers: Mittelpunkthoehen je Ebene (K x N), nimmt nach unten ab.
    Unterhalb von Gelaende + 100 m und oberhalb der Modelldecke bleibt NaN.
    """
    k_count, n = w_layers.shape
    out = np.full((len(heights), n), np.nan)
    for hi, h in enumerate(heights):
        for k in range(k_count - 1):
            z_up, z_dn = z_layers[k], z_layers[k + 1]
            inside = (z_dn <= h) & (h < z_up)
            with np.errstate(invalid="ignore", divide="ignore"):
                t = (h - z_dn) / (z_up - z_dn)  # Gewicht der oberen Ebene
                val = w_layers[k + 1] * (1 - t) + w_layers[k] * t
            out[hi] = np.where(inside, val, out[hi])
        out[hi] = np.where(h < hsurf + 100.0, np.nan, out[hi])
    return out


def cloud_on_heights(layers: np.ndarray, z_mid: np.ndarray, hsurf: np.ndarray, heights: list[int]) -> np.ndarray:
    """Werte der Modellebenen (K x N, von oben nach unten) auf feste Hoehen ueber MSL.

    Jede Hoehe steht fuer die Schicht bis zur halben Strecke zur Nachbarhoehe: es gilt der groesste Wert der Ebenen
    darin (duenner Hochnebel geht sonst verloren), ohne Ebene darin der interpolierte. Unter dem Gelaende: NaN.
    """
    k_count, n = layers.shape
    out = np.full((len(heights), n), np.nan)
    for hi, h in enumerate(heights):
        lo = (heights[hi - 1] + h) / 2 if hi else 0.0
        up = (heights[hi + 1] + h) / 2 if hi + 1 < len(heights) else h + 250.0
        inside = (z_mid >= lo) & (z_mid < up)
        best = np.where(inside, layers, -np.inf).max(axis=0)
        val = np.where(h <= z_mid[-1], layers[-1], np.where(h >= z_mid[0], layers[0], np.nan))
        for k in range(k_count - 1):
            z_up, z_dn = z_mid[k], z_mid[k + 1]
            hit = (z_dn <= h) & (h < z_up)
            with np.errstate(invalid="ignore", divide="ignore"):
                w = (h - z_dn) / (z_up - z_dn)
            with np.errstate(invalid="ignore"):   # NaN ist erlaubt: ICON-EU hat nicht jedes Feld
                val = np.where(hit, layers[k + 1] * (1 - w) + layers[k] * w, val)
        out[hi] = np.where(up <= hsurf, np.nan, np.where(np.isfinite(best), best, val))
    return out


def load_frequencies() -> dict:
    """airport_ident -> Liste "TYP FREQ" (Sprechfunk, nach Relevanz sortiert, max 3)."""
    try:
        text = get(FREQ_URL).content.decode("utf-8", errors="replace")
    except Exception as e:  # ohne Frequenzen weiterbauen
        log(f"Frequenzen uebersprungen: {type(e).__name__}: {e}")
        return {}
    by_ap: dict[str, list] = {}
    for row in csv.DictReader(io.StringIO(text)):
        ident = (row.get("airport_ident") or "").strip().upper()
        ftype = (row.get("type") or "").strip().upper()
        fmhz = (row.get("frequency_mhz") or "").strip()
        rank = FREQ_RANK.get(ftype)
        if not ident or not fmhz or rank is None:
            continue
        by_ap.setdefault(ident, []).append((rank[0], rank[1], fmhz))
    out = {}
    for ident, lst in by_ap.items():
        lst.sort(key=lambda t: t[0])
        seen, items = set(), []
        for _, label, fm in lst:
            key = (label, fm)
            if key in seen:
                continue
            seen.add(key)
            items.append(f"{label} {fm}")
            if len(items) >= 3:
                break
        out[ident] = items
    return out


def build_airports() -> list[dict]:
    text = get(AIRPORTS_URL).content.decode("utf-8", errors="replace")
    freqs = load_frequencies()
    out = []
    for row in csv.DictReader(io.StringIO(text)):
        try:
            lat = float(row["latitude_deg"])
            lon = float(row["longitude_deg"])
        except (TypeError, ValueError):
            continue
        if not (LAT0 - 0.5 <= lat <= LAT1 + 0.5 and LON0 - 0.5 <= lon <= LON1 + 0.5):
            continue
        if row.get("type") == "closed":
            continue
        code = (row.get("gps_code") or row.get("ident") or "").strip().upper()
        if not code:
            continue
        ident = (row.get("ident") or "").strip().upper()
        elev = row.get("elevation_ft")
        entry = {
            "code": code,
            "name": row.get("name", ""),
            "lat": round(lat, 5),
            "lon": round(lon, 5),
            "elev_ft": int(float(elev)) if elev else None,
            "type": row.get("type", ""),
        }
        fq = freqs.get(ident) or freqs.get(code)
        if fq:
            entry["freqs"] = fq
        out.append(entry)
    out.sort(key=lambda a: a["code"])
    n_freq = sum(1 for a in out if a.get("freqs"))
    log(f"Flugplatz-Frequenzen: {n_freq}/{len(out)}")
    return out


def grid_dict(lat: np.ndarray, lon: np.ndarray, step: float) -> dict:
    return {
        "lat0": float(lat[0]), "dlat": step, "nlat": int(len(lat)),
        "lon0": float(lon[0]), "dlon": step, "nlon": int(len(lon)),
        "n": int(len(lat) * len(lon)),
    }


class Gebiet:
    """Ein Ausschnitt mit eigenem Gitter, eigenen Gewichten und eigenem Paket.

    Alle Gebiete werden in einem Durchlauf gefuellt: beim DWD wird jedes Feld einmal geladen
    und dann je Gebiet auf dessen Gitter gebracht. Ein zusaetzliches Gebiet kostet also
    Rechenzeit, aber keinen zusaetzlichen Download.
    """

    def __init__(self, schluessel: str, cfg: dict, out_basis: str) -> None:
        self.key = schluessel
        self.cfg = cfg
        la0, la1 = cfg["lat"]
        lo0, lo1 = cfg["lon"]
        self.lat_c = np.arange(la0, la1 + 1e-9, cfg["grob"])
        self.lon_c = np.arange(lo0, lo1 + 1e-9, cfg["grob"])
        self.lat_f = np.arange(la0, la1 + 1e-9, cfg["fein"])
        self.lon_f = np.arange(lo0, lo1 + 1e-9, cfg["fein"])
        # "mix" heisst: ICON-D2-Punkte und, wo es keine gibt, ICON-EU-Punkte in einem Satz
        self.quelle = "mix" if cfg["eu"] else "d2"
        self.out = os.path.join(out_basis, cfg["ordner"]) if cfg["ordner"] else out_basis
        os.makedirs(self.out, exist_ok=True)
        self.fields_meta: list[dict] = []
        self.blobs: list[np.ndarray] = []
        self.clouds_ok = True

    def gewichte(self, lat: np.ndarray, lon: np.ndarray) -> None:
        self.idx_c, self.w_c = make_weights(lat, lon, self.lat_c, self.lon_c)
        self.idx_f, self.w_f = make_weights(lat, lon, self.lat_f, self.lon_f)
        self.idx_n, self.w_n = make_weights(lat, lon, self.lat_c, self.lon_c, k=1)
        log(f"  {self.key}: grob {len(self.lat_c) * len(self.lon_c)}, "
            f"fein {len(self.lat_f) * len(self.lon_f)} Punkte, Quelle {self.quelle}")

    def werte(self, nat: dict) -> np.ndarray:
        """Das native Feld in der Fassung, die dieses Gebiet braucht."""
        return nat[self.quelle]

    def rg(self, nat: dict, grid: str = "coarse", nearest: bool = False) -> np.ndarray:
        v = self.werte(nat)
        if grid == "fine":
            return regrid(v, self.idx_f, self.w_f)
        if nearest:
            return regrid(v, self.idx_n, self.w_n)
        return regrid(v, self.idx_c, self.w_c)

    def add(self, name: str, key: str, step, level, field: np.ndarray,
            unit: str, grid: str, dtype: str) -> None:
        q, vmin, vmax = quantize(field, dtype)
        self.fields_meta.append({
            "key": key, "name": name, "step": step, "level": level,
            "unit": unit, "min": vmin, "max": vmax, "grid": grid, "dtype": dtype,
        })
        self.blobs.append(q)


def eu_ausserhalb_d2(d2_lat: np.ndarray, d2_lon: np.ndarray,
                     eu_lat: np.ndarray, eu_lon: np.ndarray,
                     lat: tuple, lon: tuple) -> np.ndarray:
    """Welche ICON-EU-Punkte im Gebiet liegen und weiter als AUSSERHALB_D2_KM von ICON-D2 weg.

    Nur diese kommen dazu. Innerhalb von ICON-D2 bleibt ICON-D2 die Quelle, so wie gewuenscht.
    """
    from scipy.spatial import cKDTree

    rand = 1.0  # Grad Zuschlag, damit die Interpolation am Rand Nachbarn findet
    drin = ((eu_lat >= lat[0] - rand) & (eu_lat <= lat[1] + rand)
            & (eu_lon >= lon[0] - rand) & (eu_lon <= lon[1] + rand))
    kand = np.flatnonzero(drin)
    if kand.size == 0:
        return np.zeros(eu_lat.size, dtype=bool)
    # Abstand in km ueber eine lokale ebene Naeherung um die Mitte des Gebiets
    mlat = 0.5 * (lat[0] + lat[1])
    kx = 111.32 * math.cos(math.radians(mlat))
    baum = cKDTree(np.column_stack([d2_lat * 111.32, d2_lon * kx]))
    d, _ = baum.query(np.column_stack([eu_lat[kand] * 111.32, eu_lon[kand] * kx]), k=1)
    raus = np.zeros(eu_lat.size, dtype=bool)
    raus[kand[d > AUSSERHALB_D2_KM]] = True
    return raus


def build(args: argparse.Namespace) -> None:
    steps = [int(s) for s in args.steps.split(",")]
    hourly = [int(s) for s in args.hourly.split(",")]
    if hourly != list(range(hourly[0], hourly[-1] + 1)) or hourly[0] != 0:
        raise SystemExit("--hourly muss lueckenlos ab 0 sein")
    levels = sorted(set(int(l) for l in args.levels.split(",")) | set(HANG_LEVELS), reverse=True)
    os.makedirs(args.out, exist_ok=True)

    gewollt = [g.strip() for g in args.gebiete.split(",") if g.strip()]
    unbekannt = [g for g in gewollt if g not in GEBIETE]
    if unbekannt:
        raise SystemExit(f"unbekannte Gebiete: {unbekannt}; moeglich: {sorted(GEBIETE)}")
    gebiete = [Gebiet(k, GEBIETE[k], args.out) for k in gewollt]
    mit_eu = any(g.quelle == "mix" for g in gebiete)

    run = args.run or find_latest_run(max(hourly))
    log(f"Lauf: {run} UTC, Schritte {steps} h, Ebenen {levels} Pa")
    log(f"Gebiete: {', '.join(g.key for g in gebiete)}")
    run_eu = None
    if mit_eu:
        run_eu = find_latest_run(max(hourly), BASE_EU)
        log(f"ICON-EU-Lauf: {run_eu} UTC (nur ausserhalb von ICON-D2)")

    with tempfile.TemporaryDirectory() as tmp:
        src_lat = decode_grib(surface_url("CLAT", run, 0), tmp)
        src_lon = decode_grib(surface_url("CLON", run, 0), tmp)
        punkte = {"d2": (src_lat, src_lon)}
        draussen = None
        if mit_eu:
            eu_lat = decode_grib(surface_url("CLAT", run_eu, 0, BASE_EU), tmp)
            eu_lon = decode_grib(surface_url("CLON", run_eu, 0, BASE_EU), tmp)
            eu_lon = np.where(eu_lon > 180.0, eu_lon - 360.0, eu_lon)
            gr = next(g.cfg for g in gebiete if g.quelle == "mix")
            draussen = eu_ausserhalb_d2(src_lat, src_lon, eu_lat, eu_lon, gr["lat"], gr["lon"])
            punkte["mix"] = (np.concatenate([src_lat, eu_lat[draussen]]),
                             np.concatenate([src_lon, eu_lon[draussen]]))
            log(f"ICON-D2-Punkte: {src_lat.size}, dazu {int(draussen.sum())} ICON-EU-Punkte "
                f"weiter als {AUSSERHALB_D2_KM:.0f} km davon entfernt")
        else:
            log(f"ICON-D2-Punkte: {src_lat.size}")
        for g in gebiete:
            g.gewichte(*punkte[g.quelle])

        def feld(d2_url: str, eu_url: str | None = None) -> dict:
            """Ein natives Feld, fuer jede gebrauchte Quelle.

            Ohne eu_url (oder wenn es das Feld in ICON-EU nicht gibt) bleiben die ICON-EU-Punkte
            leer: lieber eine Luecke, die die App als solche behandelt, als ein erfundener Wert.
            """
            a = decode_grib(d2_url, tmp)
            if not mit_eu:
                return {"d2": a}
            teil = None
            if eu_url is not None:
                try:
                    teil = decode_grib(eu_url, tmp)[draussen]
                except FileNotFoundError:
                    teil = None
            if teil is None:
                teil = np.full(int(draussen.sum()), np.nan, dtype=np.float64)
            return {"d2": a, "mix": np.concatenate([a, teil])}

        def ml_eu(var: str, k: int, step: int) -> str | None:
            """ICON-EU-Adresse der Modellebene, die auf der Hoehe der ICON-D2-Ebene k liegt."""
            if not mit_eu or var in OHNE_EU or k not in EU_EBENE:
                return None
            return model_level_url(var, run_eu, EU_EBENE[k], step, BASE_EU)

        def sf_eu(var: str, step: int) -> str | None:
            return None if (not mit_eu or var in OHNE_EU) else surface_url(var, run_eu, step, BASE_EU)

        def lv_eu(var: str, level: int, step: int) -> str | None:
            return None if (not mit_eu or var in OHNE_EU) else level_url(var, run_eu, level, step, BASE_EU)

        # ---- Statisch: Gelaende (grob und fein), Gradienten fuer Hangaufwind ----
        hs = feld(surface_url("HSURF", run, 0), sf_eu("HSURF", 0))
        for g in gebiete:
            g.add("HSURF", "HSURF", None, None, g.rg(hs), "m", "coarse", "u16")
            g.add("TERRAIN", "TERRAIN", None, None, g.rg(hs, "fine"), "m", "fine", "u16")
            g.hsurf_c = g.rg(hs)
        grad = {}
        for art, (la, lo) in punkte.items():
            grad[art] = native_slope(la, lo, hs[art])
        log("Gelaende und Hangneigung fertig")

        # Gelaende-Hoehen der Modellebenen (Segelflug)
        prefetch(model_level_url("HHL", run, k, 0) for k in HHL_LEVELS)
        if mit_eu:
            prefetch(ml_eu("HHL", k, 0) for k in HHL_LEVELS if ml_eu("HHL", k, 0))
        hhl = {}
        for k in HHL_LEVELS:
            nat = feld(model_level_url("HHL", run, k, 0), ml_eu("HHL", k, 0))
            hhl[k] = {g.key: g.rg(nat) for g in gebiete}
        for g in gebiete:
            zl = []
            for k in SOAR_MODEL_LEVELS:
                lower = hhl[k + 1][g.key] if k + 1 in hhl else g.hsurf_c
                zl.append(0.5 * (hhl[k][g.key] + lower))
            g.z_layers = np.vstack(zl)
            g.z_cloud = np.vstack([0.5 * (hhl[k][g.key] + hhl[k + 1][g.key])
                                   for k in CLOUD_MODEL_LEVELS])
        del hhl
        log(f"Ebenen-Hoehen: {len(SOAR_MODEL_LEVELS)} fuer Segelflug, "
            f"{len(CLOUD_MODEL_LEVELS)} fuer Wolken")

        # ---- Motorflug: Druckflaechen, Hangaufwind ----
        total = len(steps) * len(PRESSURE_VARS) * len(levels)
        done = 0
        for step in steps:
            prefetch(level_url(v, run, lv, step) for _, v in PRESSURE_VARS for lv in levels)
            if mit_eu:
                prefetch(lv_eu(v, lv, step) for _, v in PRESSURE_VARS for lv in levels if lv_eu(v, lv, step))
            wind_native: dict[tuple[str, int], dict] = {}
            for name, dwd_var in PRESSURE_VARS:
                for level in levels:
                    nat = feld(level_url(dwd_var, run, level, step), lv_eu(dwd_var, level, step))
                    if name == "GH":
                        nat = {a: v / G0 for a, v in nat.items()}   # m^2/s^2 -> geopotentielle Hoehe
                    if name in ("U", "V") and level in HANG_LEVELS:
                        wind_native[(name, level)] = nat
                    for g in gebiete:
                        g.add(name, f"{name}|{step}|{level}", step, level,
                              g.rg(nat), PRESSURE_UNITS[name], "coarse", "u16")
                    done += 1
                    if done % 16 == 0 or done == total:
                        log(f"  Druckflaechen {done}/{total}")
            for level in HANG_LEVELS:
                u, v = wind_native[("U", level)], wind_native[("V", level)]
                auf = {}
                for art in punkte:
                    ge, gn = grad[art]
                    auf[art] = u[art] * ge + v[art] * gn   # > 0: Wind weht den Hang hinauf
                for g in gebiete:
                    g.add("HANG", f"HANG|{step}|{level}", step, level,
                          g.rg(auf, "fine"), "m/s", "fine", "u8")

        # ---- Segelflug: Vertikalwind auf Hoehen, Wolken ----
        for step in steps:
            prefetch(model_level_url("W", run, k, step) for k in SOAR_MODEL_LEVELS)
            prefetch(surface_url(v, run, step) for _, v, _ in SURFACE_VARS)
            if mit_eu:
                prefetch(ml_eu("W", k, step) for k in SOAR_MODEL_LEVELS if ml_eu("W", k, step))
                prefetch(sf_eu(v, step) for _, v, _ in SURFACE_VARS if sf_eu(v, step))
            if any(g.clouds_ok for g in gebiete):
                prefetch(model_level_url(v, run, k, step) for _, v, _, _ in CLOUD_VARS
                         for k in CLOUD_MODEL_LEVELS)
                if mit_eu:
                    prefetch(ml_eu(v, k, step) for _, v, _, _ in CLOUD_VARS
                             for k in CLOUD_MODEL_LEVELS if ml_eu(v, k, step))
            w_nat = [feld(model_level_url("W", run, k, step), ml_eu("W", k, step))
                     for k in SOAR_MODEL_LEVELS]
            for g in gebiete:
                w_layers = np.vstack([g.rg(n) for n in w_nat])
                w_heights = heights_from_layers(w_layers, g.z_layers, g.hsurf_c, HEIGHTS_M)
                for hi, h in enumerate(HEIGHTS_M):
                    g.add("W", f"W|{step}|{h}", step, h, w_heights[hi], "m/s", "coarse", "u16")
            del w_nat
            for name, dwd_var, unit in SURFACE_VARS:
                nat = feld(surface_url(dwd_var, run, step), sf_eu(dwd_var, step))
                for g in gebiete:
                    g.add(name, f"{name}|{step}|-", step, None, g.rg(nat), unit, "coarse", "u16")
            for name, dwd_var, unit, factor in CLOUD_VARS:
                if not any(g.clouds_ok for g in gebiete):
                    break
                try:
                    lay_nat = [feld(model_level_url(dwd_var, run, k, step), ml_eu(dwd_var, k, step))
                               for k in CLOUD_MODEL_LEVELS]
                except FileNotFoundError:  # ohne diese Felder schaetzt die App die Wolken aus der Feuchte
                    log(f"  {name} nicht vorhanden, Wolken je Hoehe ausgelassen")
                    for g in gebiete:
                        g.clouds_ok = False
                    break
                for g in gebiete:
                    lay = np.vstack([g.rg(n) for n in lay_nat]) * factor
                    on_h = cloud_on_heights(lay, g.z_cloud, g.hsurf_c, CLOUD_HEIGHTS_M)
                    for hi, h in enumerate(CLOUD_HEIGHTS_M):
                        g.add(name, f"{name}|{step}|{h}", step, h, on_h[hi], unit, "coarse", "u8")
                del lay_nat
            log(f"  Segelflug- und Wolkenfelder Schritt +{step} h fertig")

        # ---- Stuendlich: Wolkenschichten und Niederschlagsmenge je Stunde ----
        prev_acc = None
        prefetch(surface_url(v, run, step) for step in hourly for _, v, _ in HOURLY_VARS)
        if mit_eu:
            prefetch(sf_eu(v, step) for step in hourly for _, v, _ in HOURLY_VARS if sf_eu(v, step))
        for step in hourly:
            for name, dwd_var, unit in HOURLY_VARS:
                if name == "RR":
                    acc = feld(surface_url(dwd_var, run, step), sf_eu(dwd_var, step))
                    if step == 0:
                        nat = {a: np.zeros_like(v) for a, v in acc.items()}
                    else:
                        nat = {a: np.maximum(v - prev_acc[a], 0.0) for a, v in acc.items()}
                    prev_acc = acc
                else:
                    try:
                        nat = feld(surface_url(dwd_var, run, step), sf_eu(dwd_var, step))
                    except FileNotFoundError:
                        if name not in OPTIONAL_VARS:
                            raise
                        log(f"  {name} fuer +{step} h nicht vorhanden, ausgelassen")
                        continue
                for g in gebiete:
                    g.add(name, f"{name}|{step}|-", step, None,
                          g.rg(nat, nearest=name in NEAREST_VARS), unit, "coarse", "u16")
            log(f"  Stündliche Felder +{step} h fertig")

    built = datetime.now(timezone.utc)
    for g in gebiete:
        schreibe_paket(g, args, run, run_eu, built, steps, hourly, levels)

    if not args.skip_airports:
        airports = build_airports()
        for g in gebiete:
            with open(os.path.join(g.out, "airports.json"), "w", encoding="utf-8") as f:
                json.dump(airports, f, ensure_ascii=False)
        log(f"Flugplaetze: {len(airports)}")

    if not getattr(args, "skip_sigmet", False):
        write_sigmets(args.out)
        # SIGMET gilt fuer alle Gebiete gleich; einmal holen, in jeden Ordner legen
        quelle = os.path.join(args.out, "sigmet.json")
        for g in gebiete:
            ziel = os.path.join(g.out, "sigmet.json")
            if os.path.exists(quelle) and os.path.abspath(ziel) != os.path.abspath(quelle):
                shutil.copyfile(quelle, ziel)


def schreibe_paket(g: "Gebiet", args: argparse.Namespace, run: str, run_eu: str | None,
                   built: datetime, steps: list, hourly: list, levels: list) -> None:
    """Felder eines Gebiets als Paket und Manifest ablegen."""
    fields_meta, blobs = g.fields_meta, g.blobs
    if not g.clouds_ok:  # nur vollstaendig mitgeben, sonst wechselt die App das Verfahren
        keep = [i for i, m in enumerate(fields_meta) if m["name"] not in {v[0] for v in CLOUD_VARS}]
        fields_meta, blobs = [fields_meta[i] for i in keep], [blobs[i] for i in keep]

    # Bytes schreiben; jedes Feld beginnt auf gerader Byte-Position
    chunks: list[bytes] = []
    offset = 0
    for meta, q in zip(fields_meta, blobs):
        if offset % 2:
            chunks.append(b"\x00")
            offset += 1
        raw = q.tobytes()
        meta["offset"] = offset
        meta["n"] = int(q.size)
        chunks.append(raw)
        offset += len(raw)
    bin_path = os.path.join(g.out, "pack.bin.gz")
    with gzip.open(bin_path, "wb", compresslevel=9) as f:
        f.write(b"".join(chunks))
    # Eigener Name je Paket: GitHub Pages haelt jede Datei bis zu 10 min im Zwischenspeicher
    # und beachtet ?v=... nicht. Unter festem Namen traefen neues Verzeichnis und altes Paket aufeinander.
    pack_name = built.strftime("pack-%Y%m%dT%H%M%SZ.bin.gz")
    shutil.copyfile(bin_path, os.path.join(g.out, pack_name))

    modell = "DWD ICON-D2 (2,2 km)"
    if g.quelle == "mix":
        modell = "DWD ICON-D2 (2,2 km), ausserhalb ICON-EU (6,9 km)"
    manifest = {
        "format": FORMAT,
        "model": modell,
        "region": g.key,
        "region_name": g.cfg["name"],
        "run": run.replace("T", " ") + " UTC",
        "run_iso": run + "Z",
        "generated": built.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pack": pack_name,
        "grids": {
            "coarse": grid_dict(g.lat_c, g.lon_c, g.cfg["grob"]),
            "fine": grid_dict(g.lat_f, g.lon_f, g.cfg["fein"]),
        },
        "steps_h": hourly,
        "pressure_steps_h": steps,
        "levels_pa": levels,
        "hang_levels_pa": HANG_LEVELS,
        "heights_m": HEIGHTS_M,
        "cloud_heights_m": CLOUD_HEIGHTS_M if g.clouds_ok else None,
        "encoding": {
            "u16": "value = min + q / 65534 * (max - min); q = 65535 means no value",
            "u8": "value = min + q / 254 * (max - min); q = 255 means no value",
        },
        "compression": "gzip",
        "fields": fields_meta,
        "bounds": {"lat": list(g.cfg["lat"]), "lon": list(g.cfg["lon"])},
    }
    if g.quelle == "mix":
        manifest["run_eu"] = (run_eu.replace("T", " ") + " UTC") if run_eu else None
        manifest["eu_hinweis"] = (
            "Ausserhalb des ICON-D2-Gebiets stammen die Werte aus ICON-EU: 6,9 statt 2,2 km "
            "Maschenweite, bodennah bis 477 statt 262 m hinab. An der Grenze wechselt die "
            "Aufloesung. Quellwolken-Unter- und -Obergrenze gibt es dort nicht."
        )
    with open(os.path.join(g.out, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    log(f"Paket {g.key}: {bin_path} ({os.path.getsize(bin_path) / 1e6:.1f} MB, "
        f"{len(fields_meta)} Felder)")


# ---------- SIGMET (airportmap.de, serverseitig; im Browser per CORS nicht abrufbar) ----------
SIGMET_URL = "https://airportmap.de/de/weather/sigmets"
# Mitteleuropa: FIR-Laenderpraefixe rund um den Kartenausschnitt (Alpen + Nachbarn)
SIGMET_FIR_PREFIXES = (
    "ED", "ET", "LO", "LS", "LI", "LK", "LZ", "LH", "LJ", "LD",
    "LF", "EB", "EH", "EL", "EP",
)
HAZ_LABEL = {
    "TS": "Gewitter", "TSGR": "Gewitter/Hagel", "EMBD": "eingelagerte Gewitter",
    "TURB": "Turbulenz", "ICE": "Vereisung", "MTW": "Leewellen/Gebirgswellen",
    "DS": "Staubsturm", "SS": "Sandsturm", "VA": "Vulkanasche", "TC": "Tropensturm",
    "GR": "Hagel", "FC": "Tornado/Wasserhose", "SQ": "Boeenwalze", "FZRA": "gefrierender Regen",
}
_TAG_RE = re.compile(r"<[^>]+>")
_SIG_BLOCK_RE = re.compile(r'<div class="sigmet ([^"]*)">(.*?)</div>\s*</div>', re.S)
_SIG_RAW_RE = re.compile(r'<div class="sigmet-raw[^"]*">(.*?)</div>', re.S)
_HAZ_RE = re.compile(r"hazard-([A-Za-z0-9]+)")


def _clean_text(s: str) -> str:
    """HTML-Schnipsel zu reinem Text: Tags raus, Entities aufloesen, Leerraum normalisieren."""
    s = _TAG_RE.sub(" ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def build_sigmets() -> dict:
    """Aktive SIGMET von airportmap.de holen und auf Mitteleuropa filtern.

    Reiner Rohtext pro Meldung – keine Interpretation, um nichts zu verfaelschen.
    """
    # Kurz halten: haengt die Seite, darf das fertige Wetterpaket nicht am Zeitlimit scheitern (24.12.2026)
    page = get(SIGMET_URL, retries=2, timeout=20).text
    # Rohtext-Blöcke robust einzeln greifen (unabhaengig von der Blockklammer-Regex)
    raws = _SIG_RAW_RE.findall(page)
    # Gefahrencode je Block in Reihenfolge (aus der class="sigmet hazard-XX ...")
    hazards = re.findall(r'<div class="sigmet (hazard-[^"]*)">', page)
    out = []
    seen = set()
    for i, raw_html in enumerate(raws):
        raw = _clean_text(raw_html)
        if not raw or raw in seen:
            continue
        # FIR ist die ICAO-Kennung direkt vor "SIGMET" (der Rohtext beginnt mit dem WMO-Header)
        m_fir = re.search(r"\b([A-Z]{4})\s+SIGMET\b", raw)
        fir = m_fir.group(1).upper() if m_fir else ""
        if not (fir and fir[:2] in SIGMET_FIR_PREFIXES):
            continue
        haz_code = ""
        if i < len(hazards):
            m = _HAZ_RE.search(hazards[i])
            if m:
                haz_code = m.group(1).upper()
        hazard = HAZ_LABEL.get(haz_code, haz_code) if haz_code else ""
        seen.add(raw)
        out.append({"fir": fir, "hazard": hazard, "raw": raw})
    return {
        "fetched": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "source": "airportmap.de",
        "sigmets": out,
    }


def write_sigmets(out_dir: str) -> None:
    """SIGMET holen und schreiben. Bei Fehler leere Datei mit error-Feld (Frontend warnt dann)."""
    path = os.path.join(out_dir, "sigmet.json")
    try:
        sig = build_sigmets()
        with open(path, "w", encoding="utf-8") as f:
            json.dump(sig, f, ensure_ascii=False)
        log(f"SIGMET: {len(sig['sigmets'])} (Mitteleuropa)")
    except Exception as e:  # Netz/Layout-Aenderung: nicht den ganzen Build abbrechen
        with open(path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "fetched": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                    "source": "airportmap.de",
                    "sigmets": [],
                    "error": f"{type(e).__name__}: {e}",
                },
                f,
                ensure_ascii=False,
            )
        log(f"SIGMET uebersprungen: {type(e).__name__}: {e}")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", default=os.path.join("..", "web", "data"))
    p.add_argument("--run", help="Lauf erzwingen, z. B. 2026-12-18T06:00")
    p.add_argument("--steps", default=",".join(map(str, DEFAULT_STEPS)))
    p.add_argument("--hourly", default=",".join(map(str, HOURLY_STEPS)))
    p.add_argument("--levels", default=",".join(map(str, DEFAULT_LEVELS)))
    p.add_argument("--step-deg", type=float, default=DEFAULT_STEP_DEG,
                   help="nicht mehr benutzt; die Maschenweite steht je Gebiet in GEBIETE")
    p.add_argument("--gebiete", default=DEFAULT_GEBIETE,
                   help="welche Pakete bauen, mit Komma getrennt: " + ", ".join(sorted(GEBIETE)))
    p.add_argument("--skip-airports", action="store_true")
    p.add_argument("--skip-sigmet", action="store_true")
    args = p.parse_args()
    try:
        build(args)
    except Exception as e:  # Fehler klar melden, damit der Workflow rot wird
        log(f"FEHLER: {type(e).__name__}: {e}")
        _pool.shutdown(wait=False, cancel_futures=True)  # wartende Downloads nicht mehr abarbeiten
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
