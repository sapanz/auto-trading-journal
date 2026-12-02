/* Sync page: start the fetch workflow and watch it finish. Talks only to this
 * site's own /api/sync/* endpoints (the GitHub token never reaches the browser).
 * DOM is built with textContent, never HTML strings. */
(function () {
  'use strict';

  var root = document.getElementById('sync-root');
  var btn = document.getElementById('sync-btn');
  var msg = document.getElementById('sync-msg');
  var runsBox = document.getElementById('sync-runs');
  if (!root || root.dataset.configured !== 'true' || !btn) return;

  var POLL_FAST_MS = 3000, POLL_SLOW_MS = 10000, WAIT_FOR_RUN_MS = 90000, WATCH_MS = 4 * 60000;
  var pending = null;     // {baseline: newest run id before we started, since: ms, found: bool}
  var timer = null, cooldownTimer = null, cooldownLeft = 0;

  function el(tag, attrs, kids) {
    var n = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      var v = attrs[k];
      if (v === null || v === undefined || v === false) return;
      if (k === 'class') n.className = v; else if (k === 'text') n.textContent = v; else n.setAttribute(k, v);
    });
    (kids || []).forEach(function (c) { if (c) n.appendChild(typeof c === 'object' ? c : document.createTextNode(String(c))); });
    return n;
  }

  function say(text, kind) { msg.textContent = text; msg.className = 'sync-msg' + (kind ? ' ' + kind : ''); }

  function ist(iso) {
    try {
      return new Date(iso).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata', day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit', hour12: true }) + ' IST';
    } catch (e) { return iso; }
  }

  function describe(run) {
    if (run.status === 'queued' || run.status === 'waiting' || run.status === 'requested' || run.status === 'pending') return { label: 'Waiting to start', kind: 'active' };
    if (run.status === 'in_progress') return { label: 'Running…', kind: 'active' };
    if (run.conclusion === 'success') return { label: 'Done', kind: 'ok' };
    if (run.conclusion === 'cancelled') return { label: 'Cancelled', kind: 'warn' };
    return { label: 'Failed', kind: 'bad' };
  }

  function resultText(run) {
    var r = run.result;
    if (!r) return '';
    if (r.fetched === 0) return 'Fetched 0 trades — nothing to sync';
    return 'Fetched ' + r.fetched + (r.fetched === 1 ? ' trade' : ' trades') + ', ' + r.imported + ' new' + (r.skipped ? ', ' + r.skipped + ' already there' : '');
  }

  function renderRuns(runs) {
    if (!runsBox) return;
    if (!runs.length) { runsBox.replaceChildren(el('p', { class: 'muted-note', text: 'No runs yet.' })); return; }
    var head = el('tr', {}, ['Started', 'How', 'Status', 'Result', ''].map(function (h) { return el('th', { text: h }); }));
    var body = runs.map(function (run) {
      var d = describe(run);
      return el('tr', {}, [
        el('td', { text: ist(run.createdAt) }),
        el('td', { text: run.event === 'schedule' ? 'Scheduled' : 'Manual' }),
        el('td', {}, [el('span', { class: 'sync-pill ' + d.kind, text: d.label })]),
        el('td', { text: resultText(run) }),
        el('td', {}, [el('a', { href: run.url, target: '_blank', rel: 'noopener', text: 'Details' })]),
      ]);
    });
    runsBox.replaceChildren(el('div', { class: 'table-scroll' }, [el('table', { class: 'data-table' }, [el('thead', {}, [head]), el('tbody', {}, body)])]));
  }

  function setCooldown(seconds) {
    cooldownLeft = seconds;
    if (cooldownTimer) clearInterval(cooldownTimer);
    function paint() {
      btn.disabled = cooldownLeft > 0 || !!(pending && pending.busy);
      btn.textContent = cooldownLeft > 0 ? 'Sync again in ' + cooldownLeft + 's' : 'Sync now';
    }
    paint();
    if (cooldownLeft > 0) {
      cooldownTimer = setInterval(function () { cooldownLeft--; paint(); if (cooldownLeft <= 0) clearInterval(cooldownTimer); }, 1000);
    }
  }

  function fetchStatus() {
    return fetch('/api/sync/status', { credentials: 'same-origin', headers: { Accept: 'application/json' } }).then(function (r) {
      if (r.redirected || !(r.headers.get('content-type') || '').includes('json')) throw new Error('Your session expired — reload the page and sign in again.');
      return r.json();
    });
  }

  function newestId(runs) { return runs.reduce(function (a, r) { return Math.max(a, r.id); }, 0); }

  function schedule(ms) { if (timer) clearTimeout(timer); timer = setTimeout(poll, ms); }

  function poll() {
    fetchStatus().then(function (s) {
      if (s.error) { say(s.error, 'bad'); renderRuns(s.runs || []); return; }
      renderRuns(s.runs);
      if (!pending) {
        setCooldown(s.cooldown || 0);
        var active = s.runs.some(function (r) { return r.status !== 'completed'; });
        if (active) schedule(POLL_SLOW_MS);
        return;
      }
      var mine = s.runs.filter(function (r) { return r.id > pending.baseline; })[0];
      if (!mine) {
        if (Date.now() - pending.since > WAIT_FOR_RUN_MS) { say('GitHub accepted the request but the run hasn’t appeared yet. Check the list below in a minute.', 'warn'); pending.busy = false; setCooldown(s.cooldown || 0); pending = null; return; }
        say('Asked GitHub to start a sync…', ''); schedule(POLL_FAST_MS); return;
      }
      var d = describe(mine);
      if (mine.status !== 'completed') {
        say(d.label === 'Waiting to start' ? 'Waiting for GitHub to start the run…' : 'Syncing with Zerodha…', '');
        if (Date.now() - pending.since > WATCH_MS) { say('Still running — it will appear in the list when it finishes.', 'warn'); pending.busy = false; pending = null; setCooldown(s.cooldown || 0); return; }
        schedule(POLL_FAST_MS); return;
      }
      pending.busy = false; pending = null; setCooldown(s.cooldown || 0);
      if (mine.conclusion === 'success') {
        var t = resultText(mine);
        say(t ? 'Done — ' + t.charAt(0).toLowerCase() + t.slice(1) + '.' : 'Done.', 'ok');
      } else {
        say('The run ' + d.label.toLowerCase() + ' — open it below for details.', 'bad');
      }
    }).catch(function (e) { say(e.message || 'Couldn’t read the sync status.', 'bad'); if (pending) { pending.busy = false; pending = null; btn.disabled = false; } });
  }

  btn.addEventListener('click', function () {
    btn.disabled = true; say('Starting…', '');
    fetchStatus().then(function (s) {
      var baseline = newestId(s.runs || []);
      return fetch('/api/sync/run', { method: 'POST', credentials: 'same-origin', headers: { Accept: 'application/json' } }).then(function (r) {
        if (r.redirected || !(r.headers.get('content-type') || '').includes('json')) throw new Error('Your session expired — reload the page and sign in again.');
        return r.json().then(function (j) { return { ok: r.ok, body: j, baseline: baseline }; });
      });
    }).then(function (res) {
      if (!res.ok) {
        say(res.body.error || 'Couldn’t start the sync.', res.body.retryAfter ? 'warn' : 'bad');
        setCooldown(res.body.retryAfter || 0); if (!res.body.retryAfter) btn.disabled = false; return;
      }
      pending = { baseline: res.baseline, since: Date.now(), busy: true };
      btn.textContent = 'Syncing…'; say('Asked GitHub to start a sync…', '');
      schedule(POLL_FAST_MS);
    }).catch(function (e) { say(e.message || 'Couldn’t start the sync.', 'bad'); btn.disabled = false; });
  });

  poll();
})();
