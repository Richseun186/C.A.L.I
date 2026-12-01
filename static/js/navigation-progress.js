(function () {
  const root = document.documentElement;
  let pendingStart;

  function setStatus(message) {
    const status = document.getElementById('cali-navigation-status');
    if (status) status.textContent = message;
  }

  function startProgress() {
    window.clearTimeout(pendingStart);
    pendingStart = window.setTimeout(function () {
      root.classList.add('is-navigating');
      setStatus('Loading page. Please wait.');
    }, 120);
  }

  function stopProgress() {
    window.clearTimeout(pendingStart);
    root.classList.remove('is-navigating');
    setStatus('');
  }

  function isSameOrigin(url) {
    try {
      return new URL(url, window.location.href).origin === window.location.origin;
    } catch (error) {
      return false;
    }
  }

  document.addEventListener('click', function (event) {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey ||
        event.ctrlKey || event.shiftKey || event.altKey) return;

    const target = event.target instanceof Element ? event.target : event.target.parentElement;
    const link = target && target.closest('a[href]');
    if (!link || link.hasAttribute('download') || link.target && link.target !== '_self') return;
    if (!isSameOrigin(link.href)) return;

    const destination = new URL(link.href, window.location.href);
    if (destination.pathname === window.location.pathname &&
        destination.search === window.location.search && destination.hash) return;

    startProgress();
  });

  document.addEventListener('submit', function (event) {
    const form = event.target;
    if (form.target && form.target !== '_self' || form.method === 'dialog') return;
    if (!isSameOrigin(form.action || window.location.href)) return;
    startProgress();
  });

  document.addEventListener('htmx:beforeRequest', startProgress);
  document.addEventListener('htmx:afterRequest', stopProgress);
  document.addEventListener('htmx:sendError', stopProgress);
  document.addEventListener('htmx:responseError', stopProgress);
  document.addEventListener('DOMContentLoaded', stopProgress);
  window.addEventListener('pageshow', stopProgress);
})();
