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


def find_latest_run(max_step: int) -> str:
    """Neuester Lauf, dessen letzter benoetigter Schritt bereits vorliegt."""
    runs = sorted(
        (m.group(1) for h in list_links(f"{BASE}/T_2M/r/") if (m := RUN_DIR.match(h))),
        reverse=True,
    )
    needed = f"PT{max_step:03d}H00M.grib2"
    for run in runs[:6]:
        if needed in list_links(f"{BASE}/T_2M/r/{run}/s/"):
            return run
    raise RuntimeError("Kein vollstaendiger ICON-D2-Lauf gefunden")


def surface_url(var: str, run: str, step: int) -> str:
    return f"{BASE}/{var}/r/{run}/s/PT{step:03d}H00M.grib2"


def level_url(var: str, run: str, level_pa: int, step: int) -> str:
    return f"{BASE}/{var}/lvt1/100/lv1/{level_pa}/r/{run}/s/PT{step:03d}H00M.grib2"


def model_level_url(var: str, run: str, k: int, step: int) -> str:
    return f"{BASE}/{var}/lvt1/150/lv1/{k}/r/{run}/s/PT{step:03d}H00M.grib2"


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


def build(args: argparse.Namespace) -> None:
    steps = [int(s) for s in args.steps.split(",")]
    hourly = [int(s) for s in args.hourly.split(",")]
    if hourly != list(range(hourly[0], hourly[-1] + 1)) or hourly[0] != 0:
        raise SystemExit("--hourly muss lueckenlos ab 0 sein")
    levels = sorted(set(int(l) for l in args.levels.split(",")) | set(HANG_LEVELS), reverse=True)
    step_deg = args.step_deg
    os.makedirs(args.out, exist_ok=True)

    run = args.run or find_latest_run(max(hourly))
    log(f"Lauf: {run} UTC, Schritte {steps} h, Ebenen {levels} Pa, Gitter {step_deg}° / {FINE_STEP_DEG}°")

    lat_c = np.arange(LAT0, LAT1 + 1e-9, step_deg)
    lon_c = np.arange(LON0, LON1 + 1e-9, step_deg)
    lat_f = np.arange(LAT0, LAT1 + 1e-9, FINE_STEP_DEG)
    lon_f = np.arange(LON0, LON1 + 1e-9, FINE_STEP_DEG)

    with tempfile.TemporaryDirectory() as tmp:
        src_lat = decode_grib(surface_url("CLAT", run, 0), tmp)
        src_lon = decode_grib(surface_url("CLON", run, 0), tmp)
        idx_c, w_c = make_weights(src_lat, src_lon, lat_c, lon_c)
        idx_f, w_f = make_weights(src_lat, src_lon, lat_f, lon_f)
        idx_n, w_n = make_weights(src_lat, src_lon, lat_c, lon_c, k=1)  # naechster Punkt
        log(f"ICON-Punkte: {src_lat.size}, grobes Gitter: {len(lat_c) * len(lon_c)}, "
            f"feines Gitter: {len(lat_f) * len(lon_f)}")

        fields_meta: list[dict] = []
        blobs: list[np.ndarray] = []

        def add(name: str, key: str, step, level, field: np.ndarray, unit: str, grid: str, dtype: str) -> None:
            q, vmin, vmax = quantize(field, dtype)
            fields_meta.append({
                "key": key, "name": name, "step": step, "level": level,
                "unit": unit, "min": vmin, "max": vmax, "grid": grid, "dtype": dtype,
            })
            blobs.append(q)

        def native(url: str) -> np.ndarray:
            return decode_grib(url, tmp)

        # ---- Statisch: Gelaende (grob und fein), Gradienten fuer Hangaufwind ----
        hs_nat = native(surface_url("HSURF", run, 0))
        add("HSURF", "HSURF", None, None, regrid(hs_nat, idx_c, w_c), "m", "coarse", "u16")
        add("TERRAIN", "TERRAIN", None, None, regrid(hs_nat, idx_f, w_f), "m", "fine", "u16")
        grad_e, grad_n = native_slope(src_lat, src_lon, hs_nat)
        log("Gelaende und Hangneigung fertig")

        # Gelaende-Hoehen der Modellebenen (Segelflug)
        prefetch(model_level_url("HHL", run, k, 0) for k in HHL_LEVELS)
        hhl = {k: regrid(native(model_level_url("HHL", run, k, 0)), idx_c, w_c) for k in HHL_LEVELS}
        hsurf_c = regrid(hs_nat, idx_c, w_c)
        z_layers = []
        for k in SOAR_MODEL_LEVELS:
            lower = hhl[k + 1] if k + 1 in hhl else hsurf_c
            z_layers.append(0.5 * (hhl[k] + lower))
        z_layers = np.vstack(z_layers)  # K x N, Mittelpunkte der Modellebenen
        z_cloud = np.vstack([0.5 * (hhl[k] + hhl[k + 1]) for k in CLOUD_MODEL_LEVELS])
        log(f"Ebenen-Hoehen: {len(SOAR_MODEL_LEVELS)} fuer Segelflug, {len(CLOUD_MODEL_LEVELS)} fuer Wolken")

        # ---- Motorflug: Druckflaechen, Hangaufwind ----
        total = len(steps) * len(PRESSURE_VARS) * len(levels)
        done = 0
        for step in steps:
            prefetch(level_url(v, run, lv, step) for _, v in PRESSURE_VARS for lv in levels)
            wind_native: dict[tuple[str, int], np.ndarray] = {}
            for name, dwd_var in PRESSURE_VARS:
                for level in levels:
                    values = native(level_url(dwd_var, run, level, step))
                    if name == "GH":
                        values = values / G0  # Geopotential (m^2/s^2) -> geopotentielle Hoehe (m)
                    if name in ("U", "V") and level in HANG_LEVELS:
                        wind_native[(name, level)] = values
                    add(name, f"{name}|{step}|{level}", step, level,
                        regrid(values, idx_c, w_c), PRESSURE_UNITS[name], "coarse", "u16")
                    done += 1
                    if done % 16 == 0 or done == total:
                        log(f"  Druckflaechen {done}/{total}")
            for level in HANG_LEVELS:
                u, v = wind_native[("U", level)], wind_native[("V", level)]
                upslope = u * grad_e + v * grad_n  # > 0: Wind weht den Hang hinauf
                add("HANG", f"HANG|{step}|{level}", step, level,
                    regrid(upslope, idx_f, w_f), "m/s", "fine", "u8")

        # ---- Segelflug: Vertikalwind auf Hoehen, Wolken ----
        clouds_ok = True
        for step in steps:
            prefetch(model_level_url("W", run, k, step) for k in SOAR_MODEL_LEVELS)
            prefetch(surface_url(v, run, step) for _, v, _ in SURFACE_VARS)
            if clouds_ok:
                prefetch(model_level_url(v, run, k, step) for _, v, _, _ in CLOUD_VARS for k in CLOUD_MODEL_LEVELS)
            w_layers = np.vstack([regrid(native(model_level_url("W", run, k, step)), idx_c, w_c)
                                  for k in SOAR_MODEL_LEVELS])
            w_heights = heights_from_layers(w_layers, z_layers, hsurf_c, HEIGHTS_M)
            for hi, h in enumerate(HEIGHTS_M):
                add("W", f"W|{step}|{h}", step, h, w_heights[hi], "m/s", "coarse", "u16")
            for name, dwd_var, unit in SURFACE_VARS:
                add(name, f"{name}|{step}|-", step, None,
                    regrid(native(surface_url(dwd_var, run, step)), idx_c, w_c), unit, "coarse", "u16")
            for name, dwd_var, unit, factor in CLOUD_VARS if clouds_ok else []:
                try:
                    lay = np.vstack([regrid(native(model_level_url(dwd_var, run, k, step)), idx_c, w_c)
                                     for k in CLOUD_MODEL_LEVELS]) * factor
                except FileNotFoundError:  # ohne diese Felder schaetzt die App die Wolken aus der Feuchte
                    log(f"  {name} nicht vorhanden, Wolken je Hoehe ausgelassen")
                    clouds_ok = False
                    break
                on_h = cloud_on_heights(lay, z_cloud, hsurf_c, CLOUD_HEIGHTS_M)
                for hi, h in enumerate(CLOUD_HEIGHTS_M):
                    add(name, f"{name}|{step}|{h}", step, h, on_h[hi], unit, "coarse", "u8")
            log(f"  Segelflug- und Wolkenfelder Schritt +{step} h fertig")

        # ---- Stuendlich: Wolkenschichten und Niederschlagsmenge je Stunde ----
        prev_acc = None
        prefetch(surface_url(v, run, step) for step in hourly for _, v, _ in HOURLY_VARS)
        for step in hourly:
            for name, dwd_var, unit in HOURLY_VARS:
                if name == "RR":
                    acc = native(surface_url(dwd_var, run, step))
                    rate = np.zeros_like(acc) if step == 0 else np.maximum(acc - prev_acc, 0.0)
                    prev_acc = acc
                    values = rate
                else:
                    try:
                        values = native(surface_url(dwd_var, run, step))
                    except FileNotFoundError:
                        if name not in OPTIONAL_VARS:
                            raise
                        log(f"  {name} fuer +{step} h nicht vorhanden, ausgelassen")
                        continue
                ii, ww = (idx_n, w_n) if name in NEAREST_VARS else (idx_c, w_c)
                add(name, f"{name}|{step}|-", step, None, regrid(values, ii, ww), unit, "coarse", "u16")
            log(f"  Stündliche Felder +{step} h fertig")

    if not clouds_ok:  # nur vollstaendig mitgeben, sonst wechselt die App zwischen den Zeitpunkten das Verfahren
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
    bin_path = os.path.join(args.out, "pack.bin.gz")
    with gzip.open(bin_path, "wb", compresslevel=9) as f:
        f.write(b"".join(chunks))
    # Eigener Name je Paket: GitHub Pages hält jede Datei bis zu 10 min im Zwischenspeicher und beachtet ?v=… nicht.
    # Unter einem festen Namen träfen neues Verzeichnis und altes Paket aufeinander.
    built = datetime.now(timezone.utc)
    pack_name = built.strftime("pack-%Y%m%dT%H%M%SZ.bin.gz")
    shutil.copyfile(bin_path, os.path.join(args.out, pack_name))

    manifest = {
        "format": FORMAT,
        "model": "DWD ICON-D2 (2,2 km)",
        "run": run.replace("T", " ") + " UTC",
        "run_iso": run + "Z",
        "generated": built.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pack": pack_name,
        "grids": {
            "coarse": grid_dict(lat_c, lon_c, step_deg),
            "fine": grid_dict(lat_f, lon_f, FINE_STEP_DEG),
        },
        "steps_h": hourly,
        "pressure_steps_h": steps,
        "levels_pa": levels,
        "hang_levels_pa": HANG_LEVELS,
        "heights_m": HEIGHTS_M,
        "cloud_heights_m": CLOUD_HEIGHTS_M if clouds_ok else None,
        "encoding": {
            "u16": "value = min + q / 65534 * (max - min); q = 65535 means no value",
            "u8": "value = min + q / 254 * (max - min); q = 255 means no value",
        },
        "compression": "gzip",
        "fields": fields_meta,
        "bounds": {"lat": [LAT0, LAT1], "lon": [LON0, LON1]},
    }
    with open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    log(f"Paket geschrieben: {bin_path} ({os.path.getsize(bin_path) / 1e6:.1f} MB)")

    if not args.skip_airports:
        airports = build_airports()
        with open(os.path.join(args.out, "airports.json"), "w", encoding="utf-8") as f:
            json.dump(airports, f, ensure_ascii=False)
        log(f"Flugplaetze: {len(airports)}")

    if not getattr(args, "skip_sigmet", False):
        write_sigmets(args.out)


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
    p.add_argument("--step-deg", type=float, default=DEFAULT_STEP_DEG)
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
