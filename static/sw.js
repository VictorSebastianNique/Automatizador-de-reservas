/* ============================================================
   ADREDI Solutions — Service Worker PWA (v1)
   Estrategia:
   - App Shell + Iconos: Precarga en install + Network-First en navegación
   - GET /api/*: Network-First con respaldo en caché para consulta offline
   - Assets estáticos (/static/*): Stale-While-Revalidate
   - Mutaciones (POST/PUT/DELETE): Red directa con respuesta JSON offline
   ============================================================ */

const STATIC_CACHE = 'adredi-static-v1';
const RUNTIME_CACHE = 'adredi-runtime-v1';

const PRECACHE_URLS = [
  '/',
  '/manifest.webmanifest',
  '/static/adredi-icon.png',
  '/static/apple-touch-icon.png',
  '/static/favicon.svg',
  '/static/icon-192x192.png',
  '/static/icon-512x512.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(STATIC_CACHE)
      .then((cache) => cache.addAll(PRECACHE_URLS))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((key) => key !== STATIC_CACHE && key !== RUNTIME_CACHE)
            .map((key) => caches.delete(key))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'SKIP_WAITING') {
    self.skipWaiting();
  }
});

self.addEventListener('fetch', (event) => {
  const { request } = event;
  const url = new URL(request.url);

  if (url.origin !== self.location.origin) {
    return;
  }

  // Mutaciones: siempre a la red
  if (request.method !== 'GET') {
    event.respondWith(
      fetch(request).catch(() =>
        new Response(
          JSON.stringify({
            status: 'offline',
            detail: 'Sin conexión a internet. Reconecta para guardar o emitir contratos.',
          }),
          { status: 503, headers: { 'Content-Type': 'application/json' } }
        )
      )
    );
    return;
  }

  // Navegación HTML (App Shell): Network-First con fallback a caché
  if (request.mode === 'navigate') {
    event.respondWith(
      fetch(request)
        .then((response) => {
          const clone = response.clone();
          caches.open(STATIC_CACHE).then((cache) => cache.put('/', clone));
          return response;
        })
        .catch(() => caches.match('/'))
    );
    return;
  }

  // API GET (marcas, carta, componentes, reservas): Network-First + cache offline
  if (url.pathname.startsWith('/api/') && !url.pathname.startsWith('/api/contratos/pdf/')) {
    event.respondWith(
      fetch(request)
        .then((response) => {
          if (response.ok) {
            const clone = response.clone();
            caches.open(RUNTIME_CACHE).then((cache) => cache.put(request, clone));
          }
          return response;
        })
        .catch(() =>
          caches.match(request).then((cached) =>
            cached ||
            new Response(
              JSON.stringify({ status: 'offline', detail: 'Modo sin conexión: datos no disponibles en caché.' }),
              { status: 503, headers: { 'Content-Type': 'application/json' } }
            )
          )
        )
    );
    return;
  }

  // Assets estáticos: Stale-While-Revalidate
  if (url.pathname.startsWith('/static/') || url.pathname === '/manifest.webmanifest') {
    event.respondWith(
      caches.match(request).then((cached) => {
        const networkFetch = fetch(request)
          .then((response) => {
            if (response.ok) {
              const clone = response.clone();
              caches.open(STATIC_CACHE).then((cache) => cache.put(request, clone));
            }
            return response;
          })
          .catch(() => cached);
        return cached || networkFetch;
      })
    );
  }
});
