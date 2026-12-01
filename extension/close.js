// Zephium accepts window.close() from a committed page of the installed extension.
window.addEventListener('load', async () => {
  try {
    const confirmed = await chrome.runtime.sendMessage({type: 'paintwatch.closeReady'});
    if (confirmed?.ok) window.close();
  } catch { /* The worker verifies closure and retries if this page remains. */ }
});
