// The page's service worker: served by the relay as text, never bundled. It does
// one thing: show the relay's notifications, and open what a tap names (a room
// on this page, or a woken Claude's session).
"use strict";

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));

self.addEventListener("push", (e) => {
  let m = {};
  try { m = e.data.json(); } catch {}
  e.waitUntil(self.registration.showNotification(m.title || "Claude Intercom", {
    body: m.body || "", tag: m.tag, renotify: !!m.tag, data: { url: m.url || "/" },
  }));
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  e.waitUntil(self.clients.openWindow(e.notification.data.url));
});
