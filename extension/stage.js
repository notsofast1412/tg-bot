// WebView2 may omit the URL from a tab descriptor. A content script can identify
// its own top-level staging document to the worker without guessing an active tab.
if (window.top === window && location.origin === 'http://127.0.0.1:18765' && location.pathname === '/zephium-tab') {
  chrome.runtime.sendMessage({type: 'paintwatch.stageReady'}).catch(() => {});
}
