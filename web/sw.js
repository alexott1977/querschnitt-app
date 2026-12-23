/* Service Worker: App-Huelle offline verfuegbar machen.
 * Wetterdaten (/data/) werden NICHT hier gecacht, sondern von index.html in IndexedDB gespeichert.
 */
const CACHE = 'querschnitt-shell-v3';
const SHELL = ['./', './index.html', './manifest.webmanifest', './icon.svg', './ofm/freq.json', './vendor/leaflet/leaflet.js', './vendor/leaflet/leaflet.css'];

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

// Netz zuerst (aktuelle Version), bei Offline-Betrieb aus dem Cache
self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.origin !== self.location.origin) return;
  // Wetterdaten und Höhenmodell liegen in IndexedDB, nicht im Cache der App-Hülle
  if (url.pathname.includes('/data/') || url.pathname.includes('/dem/')) return;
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
