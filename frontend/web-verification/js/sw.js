/* FEAMS service worker: lets the employee page open with no signal.
   Pages and scripts: network first (3 s), then the saved copy. */
const CACHE = "feams-shell-v1";
const SHELL = [
  "employee-dashboard.html", "employee-directory.html", "change-password.html", "index.html",
  "css/style.css", "js/ui.js", "js/config.js", "js/auth.js", "js/api.js", "js/visits.js",
  "images/company-logo.png.png"
];

self.addEventListener("install", event => {
  event.waitUntil(
    caches.open(CACHE)
      .then(cache => Promise.all(SHELL.map(url => cache.add(url).catch(() => {}))))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", event => {
  const req = event.request;
  const url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== self.location.origin) return;   // API calls are never cached

  event.respondWith((async () => {
    const cache = await caches.open(CACHE);
    try {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 3000);
      const res = await fetch(req, { signal: ctrl.signal });
      clearTimeout(timer);
      if (res && res.ok) cache.put(req, res.clone());
      return res;
    } catch (_) {
      const hit = await cache.match(req, { ignoreSearch: true });
      return hit || new Response("Offline", { status: 503, statusText: "Offline" });
    }
  })());
});
