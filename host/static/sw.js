// Caches the app shell so the "Power on" screen still opens when the computer is off.
const CACHE = "pocketdesk-v4";
const SHELL = ["./", "s/app.js", "s/app.css", "s/icon.svg", "s/icon-192.png", "manifest.webmanifest"];
self.addEventListener("install", (e) => e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting())));
self.addEventListener("activate", (e) => e.waitUntil(
  caches.keys().then((ks) => Promise.all(ks.filter((k) => k !== CACHE).map((k) => caches.delete(k)))).then(() => self.clients.claim())));
self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  // Something shared to PocketDesk from another app: the PC receives it directly. If the PC
  // can't be reached, open the app anyway so it can say so.
  if (e.request.method === "POST" && url.pathname === "/share") {
    e.respondWith(fetch(e.request).catch(() => Response.redirect("/?share_failed=offline", 303)));
    return;
  }
  if (e.request.method !== "GET" || url.origin !== location.origin || url.pathname.startsWith("/api/") || url.pathname === "/ws") return;
  // network first (so updates apply), cache fallback (so it works while the PC is off)
  e.respondWith(fetch(e.request, { cache: "no-cache" }).then((r) => {
    const copy = r.clone(); caches.open(CACHE).then((c) => c.put(e.request, copy)); return r;
  }).catch(() => caches.match(e.request, { ignoreSearch: true })));
});
