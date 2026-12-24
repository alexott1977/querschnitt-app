/* Service Worker: App-Huelle offline verfuegbar machen.
 * Wetterdaten (/data/) werden NICHT hier gecacht, sondern von index.html in IndexedDB gespeichert.
 */
const CACHE = 'querschnitt-shell-v5';
const SHELL = ['./', './index.html', './manifest.webmanifest', './icon.svg', './gafor.json', './ofm/freq.json', './vendor/leaflet/leaflet.js', './vendor/leaflet/leaflet.css'];

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k.startsWith('querschnitt-shell') && k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

// Daten zum Planen (GAFOR-Strecken, Frequenzen, Lufträume, Orte): sofort aus dem Cache, im Hintergrund erneuern
const PLAN = /\/(gafor|places)\.json$|\/ofm\/\w+\.json$/;
async function planFirst(event) {
  const cache = await caches.open(CACHE), hit = await cache.match(event.request);
  const net = fetch(event.request).then((res) => { if (res.ok) cache.put(event.request, res.clone()); return res; });
  if (!hit) return net;
  event.waitUntil(net.catch(() => {}));
  return hit;
}

// Netz zuerst (aktuelle Version), bei Offline-Betrieb aus dem Cache
self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.origin !== self.location.origin) return;
  // Wetterdaten und Höhenmodell liegen in IndexedDB, nicht im Cache der App-Hülle
  if (url.pathname.includes('/data/') || url.pathname.includes('/dem/')) return;
  // Rücksprung der NOTAM-Anmeldung: trägt einen Einmal-Code in der Adresse, gehört in keinen Speicher
  if (url.pathname.endsWith('/notam-login.html')) return;
  if (PLAN.test(url.pathname)) { event.respondWith(planFirst(event)); return; }
  event.respondWith(
    fetch(event.request)
      .then((res) => {
        if (res.ok) {
          const copy = res.clone();
          caches.open(CACHE).then((c) => c.put(event.request, copy));
        }
        return res;
      })
      .catch(() => caches.match(event.request).then((hit) => hit || caches.match('./index.html'))),
  );
});
