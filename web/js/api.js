/* Cliente assincrono para a ponte Python <-> JS (window.pywebview.api) */
(function () {
  let _readyResolve;
  const _readyPromise = new Promise((resolve) => {
    _readyResolve = resolve;
  });

  function checkReady() {
    if (window.pywebview && window.pywebview.api) {
      _readyResolve(window.pywebview.api);
      return true;
    }
    return false;
  }

  if (!checkReady()) {
    window.addEventListener("pywebviewready", () => {
      checkReady();
    });
    const poll = setInterval(() => {
      if (checkReady()) {
        clearInterval(poll);
      }
    }, 50);
  }

  const handler = {
    get(_target, prop) {
      if (prop === "ready") {
        return _readyPromise;
      }
      return async (...args) => {
        const api = await _readyPromise;
        const fn = api[prop];
        if (typeof fn !== "function") {
          throw new Error(`API method not found: ${String(prop)}`);
        }
        return fn(...args);
      };
    },
  };

  window.MirmidownApi = new Proxy({}, handler);
})();
