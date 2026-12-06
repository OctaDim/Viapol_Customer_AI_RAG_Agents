const cacheName = 'viapol-shell-2';
const shell = new Set([
  '/', '/style.css', '/app.js', '/client.js', '/locale.js', '/storage.js',
  '/view.js', '/runtime.json', '/icon.svg', '/manifest.webmanifest',
]);

self.addEventListener('install', event => {
  event.waitUntil(caches.open(cacheName).then(cache => cache.addAll([...shell])));
});

self.addEventListener('activate', event => {
  event.waitUntil(caches.keys().then(keys => Promise.all(
    keys.filter(key => key.startsWith('viapol-shell-') && key !== cacheName).map(key => caches.delete(key)),
  )));
});

self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.origin !== self.location.origin || !shell.has(url.pathname)) return;
  if (url.pathname !== '/' && url.search) return;
  event.respondWith((async () => {
    const cache = await caches.open(cacheName);
    try {
      const response = await fetch(event.request);
      if (response.ok) await cache.put(url.pathname, response.clone());
      return response;
    } catch {
      return (await cache.match(url.pathname)) || Response.error();
    }
  })());
});
