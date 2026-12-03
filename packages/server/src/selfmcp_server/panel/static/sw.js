// SelfMCP panel service worker: shows pushes and opens the linked page. A push carries a
// core-written title and a link to one of the server's own pages; the page itself still
// asks for the passkey, so nothing can be approved from a notification.
self.addEventListener("install", function () { self.skipWaiting(); });
self.addEventListener("activate", function (event) { event.waitUntil(self.clients.claim()); });

self.addEventListener("push", function (event) {
  var data = {};
  try { data = event.data ? event.data.json() : {}; } catch (e) { data = {}; }
  var url = "/panel/";
  try {
    var u = new URL(data.url || "/panel/", self.location.origin);
    if (u.origin === self.location.origin) url = u.pathname;
  } catch (e) { url = "/panel/"; }
  event.waitUntil(self.registration.showNotification(String(data.title || "SelfMCP"), {
    body: data.body ? String(data.body) : undefined,
    icon: "/panel/static/icon.svg",
    data: { url: url }
  }));
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  var url = (event.notification.data && event.notification.data.url) || "/panel/";
  event.waitUntil(self.clients.openWindow(url));
});
