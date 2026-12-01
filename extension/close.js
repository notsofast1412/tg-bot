// Migrate a completion page restored from an earlier PaintWatch installation.
const marker = location.hash.slice(1);
if (/^\d{10}-[0-9a-f]{32}$/.test(marker)) {
  location.replace('http://127.0.0.1:18765/zephium-finish/' + marker);
}
