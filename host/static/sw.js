// Caches the app shell so the "Power on" screen still opens when the computer is off.
const CACHE = "pocketdesk-v6";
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
  if (e.request.method !== "GET" || url.origin !== location.origin || url.pathname.startsWith("/api/") || url.pathname === "/ws" || url.searchParams.has("fresh")) return;
  // Network first (so updates apply), but don't wait more than 4 s when we have a saved copy:
  // if the PC is off or not answering, open the saved app (it shows "Can't reach your computer"
  // and Power on) instead of hanging on the splash screen. Error pages are never saved.
  e.respondWith((async () => {
    const net = fetch(e.request, { cache: "no-cache" }).then((r) => {
      if (r.ok) { const copy = r.clone(); caches.open(CACHE).then((c) => c.put(e.request, copy)); }
      return r;
    });
    // a versioned file (app.js?v=...) we don't have saved yet: wait for it, as an older copy
    // would pair a new page with old code; any saved copy is only for when the computer is off
    const exact = await caches.match(e.request);
    const saved = exact || await caches.match(e.request, { ignoreSearch: true });
    if (!saved) return net;
    if (!exact && url.search) { try { const r = await net; return r.ok ? r : saved; } catch { return saved; } }
    const slow = new Promise((res) => setTimeout(() => res(null), 4000));
    try {
      const r = await Promise.race([net, slow]);
      return r && r.ok ? r : saved;
    } catch { return saved; }
  })());
});
