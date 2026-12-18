'use strict';
/* Querschnitt Offline - v0.3 (Motorflug, Segelflug, Gleitschirm)
 * Liest das vom Build-Skript erzeugte Datenpaket (data/), speichert es lokal (IndexedDB)
 * und zeichnet einen vertikalen Wetterquerschnitt entlang einer ICAO-Route.
 */

const ALT_MAX_M = 7650;     // oberste Anzeigegrenze (knapp ueber FL250)
const ALT_STEP_M = 50;      // vertikale Aufloesung der Anzeige
const ROWS = Math.round(ALT_MAX_M / ALT_STEP_M) + 1;
const SAMPLE_KM = 2;        // Abstand der Stuetzpunkte entlang der Route
const RIDGE_BAND_M = 1000;  // Hangaufwind wird bis 1000 m ueber Gelaende gezeigt
const EARTH_KM = 6371.0088;
const FT_PER_M = 3.28084;
const KT_PER_MS = 1.943844;
const NM_PER_KM = 0.539957;

const MODE_LAYERS = {
  Motorflug: [['wind', 'Wind (kt)'], ['cloud', 'Feuchte / Wolken'], ['icing', 'Vereisung'], ['shear', 'Windscherung']],
  Segelflug: [['lift', 'Steigen / Sinken (m/s)'], ['wind', 'Wind (kt)'], ['cloud', 'Feuchte (RH %)']],
  Gleitschirm: [['hang', 'Hangaufwind (m/s)'], ['lift', 'Steigen / Sinken (m/s)'], ['wind', 'Wind (kt)']],
};

const LEGENDS = {
  wind: 'Windgeschwindigkeit in kt (blau = schwach, rot = stark). Pfeile: Wind entlang der Strecke, grün = Rückenwind, rot = Gegenwind.',
  cloud: 'Relative Feuchte: ab ca. 85 % weiß schattiert. Hinweis: Proxy für Wolken, keine Wolkenbedeckung aus dem Modell.',
  icing: 'Vereisungs-Indikator: gelb = möglich (−20 bis 0 °C, feucht), orange = wahrscheinlicher. Grobe Ableitung aus Temperatur und Feuchte.',
  shear: 'Scherungs-Indikator über ±300 m. Hoch = Turbulenzgefahr möglich. Kein offizieller Turbulenzwert.',
  lift: 'Vertikalwind in m/s: rot/gelb = Steigen (Thermik), blau = Sinken. Helle gestrichelte Linie = Wolkenbasis, feine Linie = Wolkenobergrenze. Bewölkung je Wegpunkt steht unter der Karte.',
  hang: 'Hangaufwind-Schätzung in m/s: Wind aus ICON-D2 mal Hangneigung (2,8 km Gelände). Rot = Wind drückt den Hang hinauf, blau = Lee/Abwind. Gezeigt nur bis 1000 m über Gelände. Schätzung, kein Ersatz für Sicht- und Windprüfung am Hang.',
};

const $ = (id) => document.getElementById(id);
const el = {
  route: $('route'), go: $('go'), layer: $('layer'), mode: $('mode'), step: $('step'), stepLabel: $('stepLabel'),
  status: $('status'), refresh: $('refresh'), gps: $('gps'), chart: $('chart'),
  legend: $('legend'), info: $('info'),
};

const state = {
  manifest: null,        // manifest.json des Pakets
  bytes: null,           // entpacktes Datenpaket (ArrayBuffer)
  index: null,           // Map: Feld-Schluessel -> Feld-Metadaten
  cache: new Map(),      // Feld-Schluessel -> Float32Array (entpackt)
  stepCache: new Map(),  // Schrittindex -> Abschnittsdaten
  airports: new Map(),   // ICAO/Code -> Flugplatz
  route: null,           // { codes, samples, waypoints, length }
  gpsWatch: null,
  pos: null,             // { lat, lon, alt, acc }
  gpsInfo: null,
};

/* ---------- Hilfsfunktionen ---------- */
const clamp = (x, lo, hi) => Math.min(hi, Math.max(lo, x));
const toRad = (d) => (d * Math.PI) / 180;
const toDeg = (r) => (r * 180) / Math.PI;
const isaHeight = (p) => 44330.8 * (1 - Math.pow(p / 101325, 0.190263));
const isaPressure = (z) => 101325 * Math.pow(1 - z / 44330.8, 1 / 0.190263);

function haversineKm(lat1, lon1, lat2, lon2) {
  const dLat = toRad(lat2 - lat1), dLon = toRad(lon2 - lon1);
  const a = Math.sin(dLat / 2) ** 2 + Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLon / 2) ** 2;
  return 2 * EARTH_KM * Math.asin(Math.min(1, Math.sqrt(a)));
}

function bearingDeg(lat1, lon1, lat2, lon2) {
  const y = Math.sin(toRad(lon2 - lon1)) * Math.cos(toRad(lat2));
  const x = Math.cos(toRad(lat1)) * Math.sin(toRad(lat2)) - Math.sin(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.cos(toRad(lon2 - lon1));
  return (toDeg(Math.atan2(y, x)) + 360) % 360;
}

function slerp(a, b, f) {
  const vec = (p) => {
    const la = toRad(p.lat), lo = toRad(p.lon);
    return [Math.cos(la) * Math.cos(lo), Math.cos(la) * Math.sin(lo), Math.sin(la)];
  };
  const A = vec(a), B = vec(b);
  const th = Math.acos(clamp(A[0] * B[0] + A[1] * B[1] + A[2] * B[2], -1, 1));
  let v = A;
  if (th > 1e-9) {
    const s1 = Math.sin((1 - f) * th) / Math.sin(th), s2 = Math.sin(f * th) / Math.sin(th);
    v = [0, 1, 2].map((i) => s1 * A[i] + s2 * B[i]);
  }
  return { lat: toDeg(Math.asin(v[2])), lon: toDeg(Math.atan2(v[1], v[0])) };
}

function setStatus(text, isError = false) {
  el.status.textContent = text;
  el.status.classList.toggle('error', isError);
}

/* ---------- Speicher (IndexedDB) ---------- */
function openDb() {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open('querschnitt', 1);
    req.onupgradeneeded = () => req.result.createObjectStore('kv');
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}
async function kvGet(key) {
  const db = await openDb();
  return new Promise((resolve, reject) => {
    const r = db.transaction('kv').objectStore('kv').get(key);
    r.onsuccess = () => resolve(r.result);
    r.onerror = () => reject(r.error);
  });
}
async function kvSet(key, value) {
  const db = await openDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction('kv', 'readwrite');
    tx.objectStore('kv').put(value, key);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
}

/* ---------- Datenpaket laden ---------- */
async function gunzip(buffer) {
  const stream = new Blob([buffer]).stream().pipeThrough(new DecompressionStream('gzip'));
  return new Response(stream).arrayBuffer();
}

async function fetchRemoteManifest() {
  try {
    const r = await fetch('data/manifest.json', { cache: 'no-cache' });
    if (r.ok) return await r.json();
  } catch (_) { /* offline */ }
  return null;
}

async function refreshPack(force = false) {
  const remote = await fetchRemoteManifest();
  const local = await kvGet('pack');
  // Neu laden, wenn Lauf, Bau-Zeitpunkt oder Format-Version sich geaendert haben
  const sameBuild = local && remote && local.manifest.generated === remote.generated && local.manifest.format === remote.format;
  if (remote && (force || !sameBuild)) {
    setStatus('Lade neues Datenpaket …');
    const [packRes, airRes] = await Promise.all([
      fetch('data/pack.bin.gz', { cache: 'no-cache' }),
      fetch('data/airports.json', { cache: 'no-cache' }),
    ]);
    if (!packRes.ok || !airRes.ok) throw new Error('Download des Datenpakets fehlgeschlagen.');
    const bytes = await gunzip(await packRes.arrayBuffer());
    const airports = await airRes.json();
    const entry = { manifest: remote, bytes, airports };
    await kvSet('pack', entry);
    return entry;
  }
  if (local) return local;
  throw new Error('Keine Daten vorhanden. Bitte einmal mit Internetverbindung öffnen.');
}

function usePack(entry) {
  state.manifest = entry.manifest;
  state.bytes = entry.bytes;
  state.index = new Map(entry.manifest.fields.map((f) => [f.key, f]));
  state.cache.clear();
  state.stepCache.clear();
  state.airports = new Map(entry.airports.map((a) => [a.code, a]));
  el.step.max = String(entry.manifest.steps_h.length - 1);
  el.step.value = '0';
}

// Feld aus dem Paket holen und nach Float32 entpacken (Kein-Wert-Code -> NaN)
function field(key) {
  let arr = state.cache.get(key);
  if (arr) return arr;
  const meta = state.index.get(key);
  if (!meta) throw new Error(`Feld fehlt im Datenpaket: ${key}`);
  const n = meta.n;
  arr = new Float32Array(n);
  if (meta.dtype === 'u8') {
    const q = new Uint8Array(state.bytes, meta.offset, n);
    const span = (meta.max - meta.min) / 254;
    for (let i = 0; i < n; i++) arr[i] = q[i] === 255 ? NaN : meta.min + q[i] * span;
  } else {
    const q = new Uint16Array(state.bytes, meta.offset, n);
    const span = (meta.max - meta.min) / 65534;
    for (let i = 0; i < n; i++) arr[i] = q[i] === 65535 ? NaN : meta.min + q[i] * span;
  }
  state.cache.set(key, arr);
  return arr;
}

// Bilineare Interpolation im Gitter g; fehlende Ecken werden ausgeblendet
function sampleGrid(arr, lat, lon, g) {
  const fy = clamp((lat - g.lat0) / g.dlat, 0, g.nlat - 1);
  const fx = clamp((lon - g.lon0) / g.dlon, 0, g.nlon - 1);
  const i0 = Math.floor(fy), j0 = Math.floor(fx);
  const i1 = Math.min(i0 + 1, g.nlat - 1), j1 = Math.min(j0 + 1, g.nlon - 1);
  const ty = fy - i0, tx = fx - j0;
  const corners = [
    [arr[i0 * g.nlon + j0], (1 - ty) * (1 - tx)],
    [arr[i0 * g.nlon + j1], (1 - ty) * tx],
    [arr[i1 * g.nlon + j0], ty * (1 - tx)],
    [arr[i1 * g.nlon + j1], ty * tx],
  ];
  let sum = 0, wsum = 0;
  for (const [v, w] of corners) {
    if (Number.isFinite(v) && w > 0) { sum += v * w; wsum += w; }
  }
  return wsum > 0 ? sum / wsum : NaN;
}

// Hilfsfunktion: Wert eines Feldes (Schluessel) an Punkt, auf dem passenden Gitter
function sampleKey(key, lat, lon) {
  const meta = state.index.get(key);
  if (!meta) return NaN;
  return sampleGrid(field(key), lat, lon, state.manifest.grids[meta.grid]);
}

/* ---------- Route ---------- */
function parseRoute(text) {
  return text.toUpperCase().split(/[\s,\-–>]+/).filter(Boolean);
}

function buildRoute(codes) {
  const pts = codes.map((c) => {
    const ap = state.airports.get(c);
    if (!ap) throw new Error(`Flugplatz „${c}“ ist im Datenpaket nicht enthalten.`);
    return ap;
  });
  if (pts.length < 2) throw new Error('Bitte mindestens zwei Flugplätze angeben, z. B. EDDM LOWI.');

  const samples = [];
  const waypoints = [{ s: 0, code: pts[0].code, lat: pts[0].lat, lon: pts[0].lon }];
  let s = 0;
  for (let k = 0; k < pts.length - 1; k++) {
    const a = pts[k], b = pts[k + 1];
    const legKm = haversineKm(a.lat, a.lon, b.lat, b.lon);
    const n = Math.max(1, Math.ceil(legKm / SAMPLE_KM));
    for (let i = 0; i < n; i++) {
      const f = i / n;
      const p = slerp(a, b, f);
      samples.push({ lat: p.lat, lon: p.lon, s: s + f * legKm });
    }
    s += legKm;
    waypoints.push({ s, code: b.code, lat: b.lat, lon: b.lon });
  }
  const last = pts[pts.length - 1];
  samples.push({ lat: last.lat, lon: last.lon, s });

  // Kurs je Stuetzpunkt (fuer Wind entlang der Strecke): zum naechsten Punkt, am Ende vom vorletzten
  const lastIdx = samples.length - 1;
  for (let j = 0; j < samples.length; j++) {
    const [from, to] = j < lastIdx ? [samples[j], samples[j + 1]] : [samples[j - 1] || samples[j], samples[j]];
    samples[j].track = bearingDeg(from.lat, from.lon, to.lat, to.lon);
  }
  return { codes: pts.map((p) => p.code), samples, waypoints, length: s };
}

/* ---------- Abschnittsdaten je Zeitschritt ---------- */
function stepData(stepIdx) {
  let sd = state.stepCache.get(stepIdx);
  if (sd) return sd;
  const m = state.manifest;
  const step = m.steps_h[stepIdx];
  const samples = state.route.samples;
  const N = samples.length;
  const gC = m.grids.coarse, gF = m.grids.fine;

  // Gelaende: feines Gitter, falls vorhanden
  const terrain = state.index.has('TERRAIN')
    ? Float64Array.from(samples, (p) => sampleGrid(field('TERRAIN'), p.lat, p.lon, gF))
    : Float64Array.from(samples, (p) => sampleGrid(field('HSURF'), p.lat, p.lon, gC));

  const vals = {};
  for (const v of ['U', 'V', 'T', 'RH']) {
    vals[v] = m.levels_pa.map((lv) => {
      const arr = field(`${v}|${step}|${lv}`);
      return Float64Array.from(samples, (p) => sampleGrid(arr, p.lat, p.lon, gC));
    });
  }

  // Hangaufwind (feines Gitter, Druckflaechen-Ebenen)
  let hang = null;
  if (m.hang_levels_pa && state.index.has(`HANG|${step}|${m.hang_levels_pa[0]}`)) {
    hang = m.hang_levels_pa.map((lv) => {
      const arr = field(`HANG|${step}|${lv}`);
      return { z: isaHeight(lv), v: Float64Array.from(samples, (p) => sampleGrid(arr, p.lat, p.lon, gF)) };
    });
  }

  // Segelflug-Daten (nur wenn im Paket vorhanden)
  let soar = null;
  if (state.index.has(`HBAS|${step}|-`)) {
    const hb = field(`HBAS|${step}|-`), ht = field(`HTOP|${step}|-`), cc = field(`CLCT|${step}|-`);
    soar = {
      base: Float64Array.from(samples, (p) => sampleGrid(hb, p.lat, p.lon, gC)),
      top: Float64Array.from(samples, (p) => sampleGrid(ht, p.lat, p.lon, gC)),
      cloud: Float64Array.from(samples, (p) => sampleGrid(cc, p.lat, p.lon, gC)),
      w: m.heights_m.map((h) => {
        const arr = field(`W|${step}|${h}`);
        return Float64Array.from(samples, (p) => sampleGrid(arr, p.lat, p.lon, gC));
      }),
    };
  }
  sd = { step, N, terrain, vals, hang, soar };
  state.stepCache.set(stepIdx, sd);
  return sd;
}

// Felder auf Hoehenzeilen (ISA-Hoehe) umrechnen, lineare Interpolation in ln(p)
function heightGrid(sd) {
  const lev = state.manifest.levels_pa;
  const N = sd.N;
  const brackets = [];
  for (let i = 0; i < ROWS; i++) {
    const p = isaPressure(i * ALT_STEP_M);
    let a, b, t;
    if (p >= lev[0]) { a = b = 0; t = 0; }
    else if (p <= lev[lev.length - 1]) { a = b = lev.length - 1; t = 0; }
    else {
      a = 0;
      while (a < lev.length - 2 && p < lev[a + 1]) a++;
      b = a + 1;
      t = (Math.log(lev[a]) - Math.log(p)) / (Math.log(lev[a]) - Math.log(lev[b]));
    }
    brackets.push({ a, b, t });
  }
  const out = {};
  for (const v of ['U', 'V', 'T', 'RH']) {
    const g = new Float32Array(ROWS * N);
    for (let i = 0; i < ROWS; i++) {
      const { a, b, t } = brackets[i];
      const va = sd.vals[v][a], vb = sd.vals[v][b];
      for (let j = 0; j < N; j++) {
        const x = va[j], y = vb[j];
        g[i * N + j] = x * (1 - t) + y * t;
      }
    }
    out[v] = g;
  }
  // Unterhalb des Gelaendes leer lassen
  for (let i = 0; i < ROWS; i++) {
    const z = i * ALT_STEP_M;
    for (let j = 0; j < N; j++) {
      if (z < sd.terrain[j]) for (const v of ['U', 'V', 'T', 'RH']) out[v][i * N + j] = NaN;
    }
  }
  return out;
}

// Vertikalwind (m/s) auf Hoehenzeilen: lineare Interpolation zwischen den Hoehen im Paket
function liftGrid(sd) {
  const H = state.manifest.heights_m;
  const N = sd.N;
  const out = new Float32Array(ROWS * N).fill(NaN);
  if (!sd.soar) return out;
  for (let i = 0; i < ROWS; i++) {
    const z = i * ALT_STEP_M;
    if (z > H[H.length - 1]) continue;
    let a = 0, b = 0, t = 0;
    if (z > H[0]) {
      a = Math.min(Math.floor((z - H[0]) / (H[1] - H[0])), H.length - 1);
      b = Math.min(a + 1, H.length - 1);
      const span = H[b] - H[a];
      t = span ? (z - H[a]) / span : 0;
    }
    const wa = sd.soar.w[a], wb = sd.soar.w[b];
    for (let j = 0; j < N; j++) {
      if (z < sd.terrain[j]) continue;
      out[i * N + j] = wa[j] * (1 - t) + wb[j] * t;
    }
  }
  return out;
}

// Hangaufwind (m/s): zwischen den zwei Druckflaechen-Ebenen interpolieren, nur 0-1000 m ueber Gelaende
function hangGrid(sd) {
  const N = sd.N;
  const out = new Float32Array(ROWS * N).fill(NaN);
  if (!sd.hang) return out;
  const [lo, hi] = sd.hang; // lo: untere Ebene (hoeheres p), hi: obere
  for (let i = 0; i < ROWS; i++) {
    const z = i * ALT_STEP_M;
    const t = clamp((z - lo.z) / (hi.z - lo.z), 0, 1);
    for (let j = 0; j < N; j++) {
      const g = sd.terrain[j];
      if (z < g || z > g + RIDGE_BAND_M) continue;
      out[i * N + j] = lo.v[j] * (1 - t) + hi.v[j] * t;
    }
  }
  return out;
}

// Anzeigewert je Zelle (Wind kt, Feuchte %, Vereisung 0-2, Scherung m/s je km)
function layerValues(layer, sd, hg) {
  const N = sd.N;
  const out = new Float32Array(ROWS * N).fill(NaN);
  for (let i = 0; i < ROWS; i++) {
    const i0 = Math.max(0, i - 6), i1 = Math.min(ROWS - 1, i + 6);
    const dz = (i1 - i0) * ALT_STEP_M;
    for (let j = 0; j < N; j++) {
      const k = i * N + j;
      const U = hg.U[k], V = hg.V[k], T = hg.T[k], RH = hg.RH[k];
      if (!Number.isFinite(U) || !Number.isFinite(V)) continue;
      if (layer === 'wind') out[k] = Math.hypot(U, V) * KT_PER_MS;
      else if (layer === 'cloud') out[k] = RH;
      else if (layer === 'icing') {
        const tc = T - 273.15;
        out[k] = tc >= -20 && tc <= 0 ? (RH >= 85 ? 2 : RH >= 70 ? 1 : 0) : 0;
      } else if (layer === 'shear') {
        const du = hg.U[i1 * N + j] - hg.U[i0 * N + j];
        const dv = hg.V[i1 * N + j] - hg.V[i0 * N + j];
        out[k] = (Math.hypot(du, dv) / dz) * 1000;
      }
    }
  }
  return out;
}

function valuesFor(layer, sd) {
  if (layer === 'lift') return liftGrid(sd);
  if (layer === 'hang') return hangGrid(sd);
  const hg = heightGrid(sd);
  return layerValues(layer, sd, hg);
}

/* ---------- Farben ---------- */
const RAMP = [[0, [30, 58, 95]], [0.25, [44, 127, 184]], [0.5, [65, 182, 196]], [0.75, [253, 174, 97]], [1, [215, 48, 39]]];
function ramp(t) {
  t = clamp(t, 0, 1);
  for (let k = 1; k < RAMP.length; k++) {
    if (t <= RAMP[k][0]) {
      const [t0, c0] = RAMP[k - 1], [t1, c1] = RAMP[k];
      const f = (t - t0) / (t1 - t0);
      return c0.map((c, n) => c + (c1[n] - c) * f);
    }
  }
  return RAMP[RAMP.length - 1][1];
}

function pixelFor(layer, v) {
  if (!Number.isFinite(v)) return null;
  if (layer === 'lift' || layer === 'hang') {
    if (Math.abs(v) < 0.2) return null;
    const a = clamp(Math.abs(v) / 2.0, 0.25, 0.9) * 255;
    return v > 0 ? [255, Math.round(200 - 140 * clamp(v / 3, 0, 1)), 60, a] : [60, 140, 255, a];
  }
  if (layer === 'wind') return [...ramp(v / 80), 235];
  if (layer === 'shear') return [...ramp(v / 10), 235];
  if (layer === 'cloud') {
    const a = clamp((v - 85) / 15, 0, 1) * 0.92;
    return a > 0 ? [255, 255, 255, a * 255] : null;
  }
  if (layer === 'icing') {
    if (v === 1) return [255, 213, 79, 150];
    if (v === 2) return [255, 112, 67, 200];
    return null;
  }
  return null;
}

/* ---------- Zeichnen ---------- */
function drawSection() {
  if (!state.route || !state.manifest) return;
  const canvas = el.chart;
  const dpr = window.devicePixelRatio || 1;
  const cssW = canvas.clientWidth || 800;
  const cssH = Math.max(320, Math.round(cssW * 0.5));
  canvas.width = Math.round(cssW * dpr);
  canvas.height = Math.round(cssH * dpr);
  canvas.style.height = `${cssH}px`;
  const ctx = canvas.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  const padL = 56, padR = 16, padT = 30, padB = 40;
  const W = cssW - padL - padR, H = cssH - padT - padB;
  const layer = el.layer.value;
  const sd = stepData(Number(el.step.value));
  const N = sd.N;
  const vals = valuesFor(layer, sd);
  const len = state.route.length;
  const xOf = (s) => padL + (s / len) * W;
  const yOf = (m) => padT + (1 - m / ALT_MAX_M) * H;

  // Hintergrund
  ctx.fillStyle = '#0b1020';
  ctx.fillRect(0, 0, cssW, cssH);
  const sky = ctx.createLinearGradient(0, padT, 0, padT + H);
  sky.addColorStop(0, '#1d3a66');
  sky.addColorStop(1, '#6fa6d6');
  ctx.fillStyle = sky;
  ctx.fillRect(padL, padT, W, H);

  // Farbfeld als Bild, gestreckt auf den Plotbereich
  const off = document.createElement('canvas');
  off.width = N;
  off.height = ROWS;
  const octx = off.getContext('2d');
  const img = octx.createImageData(N, ROWS);
  for (let i = 0; i < ROWS; i++) {
    const row = ROWS - 1 - i; // oben = hohe Hoehe
    for (let j = 0; j < N; j++) {
      const c = pixelFor(layer, vals[i * N + j]);
      const o = (row * N + j) * 4;
      if (c) { img.data[o] = c[0]; img.data[o + 1] = c[1]; img.data[o + 2] = c[2]; img.data[o + 3] = c[3]; }
    }
  }
  octx.putImageData(img, 0, 0);
  ctx.imageSmoothingEnabled = true;
  ctx.drawImage(off, padL, padT, W, H);

  // Gelaende
  ctx.beginPath();
  ctx.moveTo(xOf(0), padT + H);
  for (let j = 0; j < N; j++) ctx.lineTo(xOf(state.route.samples[j].s), yOf(sd.terrain[j]));
  ctx.lineTo(xOf(len), padT + H);
  ctx.closePath();
  ctx.fillStyle = '#4b3f2f';
  ctx.fill();
  ctx.strokeStyle = '#c9b48a';
  ctx.lineWidth = 1.2;
  ctx.stroke();

  // Wolkenbasis (gestrichelt) und Wolkenobergrenze (fein), nur Segel- und Gleitschirmflug
  if (sd.soar && el.mode.value !== 'Motorflug') {
    const drawCloudLine = (arr, dash, color) => {
      ctx.setLineDash(dash);
      ctx.strokeStyle = color;
      ctx.lineWidth = dash.length ? 2 : 1;
      ctx.beginPath();
      let pen = false;
      for (let j = 0; j < N; j++) {
        const v = arr[j];
        if (Number.isFinite(v) && v > 0) {
          const x = xOf(state.route.samples[j].s), y = yOf(v);
          if (pen) ctx.lineTo(x, y); else ctx.moveTo(x, y);
          pen = true;
        } else {
          pen = false;
        }
      }
      ctx.stroke();
      ctx.setLineDash([]);
    };
    drawCloudLine(sd.soar.base, [6, 4], 'rgba(120,220,255,0.95)');
    drawCloudLine(sd.soar.top, [], 'rgba(200,240,255,0.55)');
  }

  // Wind-Pfeile entlang der Strecke (nur Ebene Wind)
  if (layer === 'wind') {
    const hg = heightGrid(sd);
    const sStep = Math.max(1, Math.floor(N / 24));
    for (let i = 0; i < ROWS; i += 20) {
      const z = i * ALT_STEP_M;
      if (z < 300) continue;
      for (let j = 0; j < N; j += sStep) {
        const k = i * N + j;
        const U = hg.U[k], V = hg.V[k];
        if (!Number.isFinite(U)) continue;
        const th = toRad(state.route.samples[j].track);
        const comp = (U * Math.sin(th) + V * Math.cos(th)) * KT_PER_MS; // positiv = Rueckenwind
        const x = xOf(state.route.samples[j].s), y = yOf(z);
        const len2 = clamp(comp * 0.6, -18, 18);
        ctx.strokeStyle = comp >= 0 ? '#7CFC9A' : '#ff8a80';
        ctx.fillStyle = ctx.strokeStyle;
        ctx.lineWidth = 1.4;
        ctx.beginPath(); ctx.moveTo(x, y); ctx.lineTo(x + len2, y); ctx.stroke();
        ctx.font = '10px system-ui, sans-serif';
        ctx.fillText(`${Math.round(comp)}`, x - 6, y - 4);
      }
    }
  }

  // Wegpunkte
  ctx.setLineDash([4, 4]);
  ctx.strokeStyle = 'rgba(255,255,255,0.45)';
  ctx.lineWidth = 1;
  for (const wp of state.route.waypoints) {
    const x = xOf(wp.s);
    ctx.beginPath(); ctx.moveTo(x, padT); ctx.lineTo(x, padT + H); ctx.stroke();
  }
  ctx.setLineDash([]);
  ctx.fillStyle = '#fff';
  ctx.font = 'bold 12px system-ui, sans-serif';
  ctx.textAlign = 'center';
  for (const wp of state.route.waypoints) ctx.fillText(wp.code, xOf(wp.s), padT - 10);

  // Achsen
  ctx.textAlign = 'right';
  ctx.font = '11px system-ui, sans-serif';
  ctx.fillStyle = '#e6edf7';
  for (let ft = 0; ft <= 25000; ft += 5000) {
    const y = yOf(ft / FT_PER_M);
    ctx.fillText(`${ft.toLocaleString('de-DE')} ft`, padL - 6, y + 4);
    ctx.strokeStyle = 'rgba(255,255,255,0.15)';
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + W, y); ctx.stroke();
  }
  ctx.textAlign = 'center';
  const tickKm = len > 400 ? 100 : len > 150 ? 50 : 25;
  for (let km = 0; km <= len; km += tickKm) {
    ctx.fillText(`${km} km`, xOf(km), padT + H + 16);
  }

  // GPS-Position
  state.gpsInfo = null;
  if (state.pos) {
    let best = 0, bestD = Infinity;
    for (let j = 0; j < N; j++) {
      const p = state.route.samples[j];
      const d = haversineKm(state.pos.lat, state.pos.lon, p.lat, p.lon);
      if (d < bestD) { bestD = d; best = j; }
    }
    const s = state.route.samples[best].s;
    const alt = Number.isFinite(state.pos.alt) ? state.pos.alt : null;
    const x = xOf(s);
    const yTerr = yOf(sd.terrain[best]);
    ctx.fillStyle = '#ffeb3b';
    ctx.strokeStyle = '#000';
    if (alt !== null) {
      const y = yOf(alt);
      ctx.beginPath(); ctx.arc(x, y, 6, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    } else {
      ctx.beginPath(); ctx.moveTo(x, padT + 4); ctx.lineTo(x, padT + H); ctx.setLineDash([2, 3]); ctx.strokeStyle = '#ffeb3b'; ctx.stroke(); ctx.setLineDash([]);
    }
    ctx.fillStyle = '#ffeb3b';
    ctx.textAlign = 'left';
    ctx.fillText(`Du · ${bestD.toFixed(1)} km neben Route`, Math.min(x + 8, padL + W - 150), yTerr - 6);
    state.gpsInfo = { s, bestD, alt, terrain: sd.terrain[best] };
  }

  el.legend.textContent = LEGENDS[layer] || '';
  updateInfo(sd);
}

function updateInfo(sd) {
  const m = state.manifest;
  const route = state.route;
  const validMs = Date.parse(m.run_iso) + sd.step * 3600e3;
  const valid = new Date(validMs);
  const fmt = (d) => d.toLocaleString('de-DE', { timeZone: 'UTC', day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
  el.stepLabel.textContent = `+${sd.step} h · gültig ${fmt(valid)} UTC`;
  const lines = [
    `Route: ${route.codes.join(' → ')} · ${route.length.toFixed(0)} km (${(route.length * NM_PER_KM).toFixed(0)} NM)`,
    `Modell: ${m.model} · Lauf ${m.run} · erzeugt ${m.generated}`,
  ];
  if (sd.soar) {
    const cloudAt = route.waypoints.map((wp) => {
      const v = sampleKey(`CLCT|${sd.step}|-`, wp.lat, wp.lon);
      return `${wp.code} ${Number.isFinite(v) ? Math.round(v) + ' %' : 'k. A.'}`;
    });
    lines.push(`Bewölkung an Wegpunkten: ${cloudAt.join(' · ')}`);
  }
  if (state.gpsInfo) {
    const g = state.gpsInfo;
    const agl = g.alt !== null ? `${Math.round((g.alt - g.terrain) * FT_PER_M)} ft über Gelände (GPS)` : 'GPS-Höhe unbekannt';
    lines.push(`Position: ${g.bestD.toFixed(1)} km neben der Route bei ${g.s.toFixed(0)} km · ${agl}`);
  }
  el.info.textContent = lines.join('\n');
}

/* ---------- Modus und Ebenen ---------- */
// Ebenen-Auswahl passend zum Modus fuellen
function fillLayers(resetToFirst) {
  const options = MODE_LAYERS[el.mode.value] || MODE_LAYERS.Motorflug;
  const keep = el.layer.value;
  el.layer.innerHTML = '';
  for (const [value, label] of options) {
    const opt = document.createElement('option');
    opt.value = value;
    opt.textContent = label;
    el.layer.appendChild(opt);
  }
  const stillValid = options.some(([v]) => v === keep);
  el.layer.value = !resetToFirst && stillValid ? keep : options[0][0];
}

/* ---------- Route & GPS ---------- */
function runRoute() {
  try {
    const codes = parseRoute(el.route.value);
    state.route = buildRoute(codes);
    state.stepCache.clear();
    localStorage.setItem('querschnitt.route', el.route.value);
    drawSection();
    setStatus(`Route berechnet: ${state.route.codes.join(' → ')}`);
  } catch (e) {
    setStatus(e.message, true);
  }
}

function toggleGps() {
  if (state.gpsWatch !== null) {
    navigator.geolocation.clearWatch(state.gpsWatch);
    state.gpsWatch = null;
    state.pos = null;
    el.gps.textContent = 'GPS an';
    drawSection();
    return;
  }
  if (!navigator.geolocation) { setStatus('Dieser Browser hat keine Standortfunktion.', true); return; }
  el.gps.textContent = 'GPS aus';
  state.gpsWatch = navigator.geolocation.watchPosition(
    (pos) => {
      state.pos = { lat: pos.coords.latitude, lon: pos.coords.longitude, alt: pos.coords.altitude, acc: pos.coords.accuracy };
      if (state.route) drawSection();
    },
    (err) => setStatus(`GPS-Fehler: ${err.message}`, true),
    { enableHighAccuracy: true, maximumAge: 5000, timeout: 20000 },
  );
}

/* ---------- Start ---------- */
async function loadData(force = false) {
  try {
    setStatus(force ? 'Aktualisiere Datenpaket …' : 'Lade Datenstand …');
    const entry = await refreshPack(force);
    usePack(entry);
    const gen = new Date(state.manifest.generated).toLocaleString('de-DE');
    const online = navigator.onLine ? '' : ' · offline';
    setStatus(`Datenstand: Lauf ${state.manifest.run} UTC · erzeugt ${gen}${online}`);
    if (state.route) drawSection();
  } catch (e) {
    setStatus(e.message, true);
  }
}

function init() {
  const saved = localStorage.getItem('querschnitt.route');
  el.route.value = saved || 'EDDM LOWI';
  fillLayers(true);
  el.mode.addEventListener('change', () => { fillLayers(true); drawSection(); });
  el.go.addEventListener('click', runRoute);
  el.route.addEventListener('keydown', (e) => { if (e.key === 'Enter') runRoute(); });
  el.layer.addEventListener('change', drawSection);
  el.step.addEventListener('input', drawSection);
  el.gps.addEventListener('click', toggleGps);
  el.refresh.addEventListener('click', () => loadData(true));
  new ResizeObserver(() => drawSection()).observe(el.chart);
  window.addEventListener('online', () => loadData(false));
  if ('serviceWorker' in navigator && (location.protocol === 'https:' || location.hostname === 'localhost')) {
    navigator.serviceWorker.register('sw.js').catch(() => { /* ohne Offline-Shell weiter nutzbar */ });
  }
  loadData(false).then(() => runRoute());
}

init();
