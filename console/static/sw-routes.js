// Routing table for the service worker. Loaded by sw.js with importScripts, and by the tests.
// Rule: only the static app shell is ever cached. API responses and lab data are never stored.
var SHELL = [
  "/", "/index.html", "/css/app.css", "/css/monitor.css", "/manifest.webmanifest",
  "/js/app.js", "/js/util.js", "/js/overview.js", "/js/runmode.js", "/js/reviews.js", "/js/sandbox.js", "/js/rules.js", "/js/intel.js", "/js/response.js", "/js/deploy.js", "/js/models.js", "/js/monitor.js", "/js/cases.js", "/js/scale.js", "/js/defense.js",
  "/fonts/Orbitron.ttf", "/fonts/JetBrainsMono-400.woff2", "/fonts/JetBrainsMono-700.woff2", "/fonts/ChakraPetch-500.woff2", "/fonts/ChakraPetch-700.woff2", "/icons/icon-192.png", "/icons/icon-512.png", "/icons/apple-touch-icon.png"
];
var CACHE_PREFIX = "dac-console-shell-";
var CACHE_VERSION = "v10";

// "network-only": never touch the cache. "shell": network first, cache copy only for offline.
// "pass": leave the request alone.
function routeFor(method, pathname) {
  if (method !== "GET") return "pass";
  if (pathname.indexOf("/api/") === 0 || pathname === "/api") return "network-only";
  if (SHELL.indexOf(pathname) !== -1) return "shell";
  return "network-only";
}
if (typeof module !== "undefined") module.exports = { SHELL: SHELL, routeFor: routeFor, CACHE_PREFIX: CACHE_PREFIX, CACHE_VERSION: CACHE_VERSION };
