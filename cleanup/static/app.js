// Behaviour shared by every page: the worker status pill, the "Run worker"
// button, and the per-book Trash buttons. Page-specific scripts live inline in
// their own templates.
(function () {
  const POLL_MS = 5000;

  async function errorText(resp) {
    const text = await resp.text();
    try {
      const detail = JSON.parse(text).detail;
      return typeof detail === 'string' ? detail : text;
    } catch (_) {
      return text;
    }
  }

  // ----- worker status pill -----

  const pill = document.getElementById('worker-pill');

  function describeWorker(s) {
    if (!s || !s.started_at) return 'Worker: not run yet';
    if (!s.finished_at) {
      return s.current_pass
        ? `Worker: running ${s.current_pass.replaceAll('_', ' ')}`
        : 'Worker: starting';
    }
    const when = new Date(s.finished_at).toLocaleString([], {
      month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit',
    });
    let text = s.error ? `Worker: failed ${when}` : `Worker: done ${when}`;
    if (s.ai_healthy === false) text += ' · AI offline';
    return text;
  }

  async function refreshPill() {
    try {
      const resp = await fetch('/api/worker/status');
      if (!resp.ok) throw new Error(`status ${resp.status}`);
      const status = await resp.json();
      pill.textContent = describeWorker(status);
      pill.title = status.error || '';
    } catch (_) {
      pill.textContent = 'Worker: status unavailable';
      pill.title = '';
    }
  }

  async function pollPill() {
    await refreshPill();
    setTimeout(pollPill, POLL_MS);
  }
  pollPill();

  document.getElementById('run-worker').addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const resp = await fetch('/api/worker/run', {method: 'POST'});
      if (!resp.ok) {
        alert(`Failed (${resp.status}): ${await errorText(resp)}`);
        return;
      }
      const {started} = await resp.json();
      pill.textContent = started ? 'Worker: starting' : 'Worker: already running';
    } catch (err) {
      alert(`Failed: ${err.message}`);
    } finally {
      btn.disabled = false;
    }
  });

  // ----- trash buttons -----

  document.addEventListener('click', async (e) => {
    const btn = e.target.closest('.btn-trash');
    if (!btn) return;
    const card = btn.closest('.book-card');
    const bid = card.dataset.bookId;
    if (!confirm(`Move book ${bid} to trash?`)) return;
    btn.disabled = true;
    btn.textContent = 'Trashing…';
    try {
      const resp = await fetch(`/api/book/${bid}/trash`, {method: 'POST'});
      if (!resp.ok) throw new Error(`(${resp.status}) ${await errorText(resp)}`);
      card.remove();
    } catch (err) {
      btn.disabled = false;
      btn.textContent = 'Trash';
      alert(`Failed: ${err.message}`);
    }
  });
})();
