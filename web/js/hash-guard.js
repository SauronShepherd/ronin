// Recover from malformed run deep links before the module router decodes them.
// A bad bookmark must not prevent the shell from loading or surface an exception.
(() => {
  const normalizeHash = () => {
    const hash = window.location.hash;
    if (hash === '#migration') {
      const url = new URL(window.location.href);
      url.hash = '#home';
      window.history.replaceState(window.history.state, '', `${url.pathname}${url.search}${url.hash}`);
      return;
    }
    if (!hash.startsWith('#run/')) return;
    try {
      decodeURIComponent(hash.slice('#run/'.length));
    } catch {
      const url = new URL(window.location.href);
      url.hash = '#runs';
      window.history.replaceState(window.history.state, '', `${url.pathname}${url.search}${url.hash}`);
    }
  };

  normalizeHash();
  window.addEventListener('hashchange', normalizeHash, {capture: true});
})();
