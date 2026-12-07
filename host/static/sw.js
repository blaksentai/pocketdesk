// Caches the app shell so the "Power on" screen still opens when the computer is off.
const CACHE = "pocketdesk-v2";
const SHELL = ["./", "s/app.js", "s/app.css", "s/icon.svg", "s/icon-192.png", "manifest.webmanifest"];
self.addEventListener("install", (e) => e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting())));
self.addEventListener("activate", (e) => e.waitUntil(
  caches.keys().then((ks) => Promise.all(ks.filter((k) => k !== CACHE).map((k) => caches.delete(k)))).then(() => self.clients.claim())));
self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  // Something shared to PocketDesk from another app: stash it, then let the app send it to the PC
  // (the app holds the sign-in, the share sheet doesn't).
  if (e.request.method === "POST" && url.pathname === "/share") {
    e.respondWith((async () => {
      const form = await e.request.formData();
      const cache = await caches.open("pocketdesk-share");
      const files = form.getAll("files").filter((f) => f && f.size !== undefined);
      for (let i = 0; i < files.length; i++) {
        await cache.put("/shared-file-" + i, new Response(files[i], {
          headers: { "Content-Type": files[i].type || "application/octet-stream", "X-Name": encodeURIComponent(files[i].name) } }));
      }
      await cache.put("/shared-data", new Response(JSON.stringify({
        title: form.get("title") || "", text: form.get("text") || "", url: form.get("url") || "", files: files.length })));
      return Response.redirect("/?shared=1", 303);
    })());
    return;
  }
  if (e.request.method !== "GET" || url.origin !== location.origin || url.pathname.startsWith("/api/") || url.pathname === "/ws") return;
  // network first (so updates apply), cache fallback (so it works while the PC is off)
  e.respondWith(fetch(e.request).then((r) => {
    const copy = r.clone(); caches.open(CACHE).then((c) => c.put(e.request, copy)); return r;
  }).catch(() => caches.match(e.request, { ignoreSearch: true })));
});
