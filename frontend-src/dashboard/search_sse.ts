// @ts-nocheck
// Search SSE Progress Panel
// ==========================
// Reusable SSE-based search progress panel for the dashboard.

// One search stream runs at a time; later searches wait in `searchQueue`.
let activeSearchEventSource = null;
let activeSearchJob = null;
let hidePanelTimer = null;
const searchQueue = [];
// The server sends a heartbeat every 15 s, so this long without any event means
// the stream is dead.
const INACTIVITY_TIMEOUT_MS = 60000;
let inactivityTimeoutMs = INACTIVITY_TIMEOUT_MS;
// key -> { state: 'queued' | 'running' | 'failed' | 'partial', message }. Renderers read this
// so indicators survive a details re-render.
const searchStates = new Map();

// Tests shorten the timeout; no argument restores it.
export function setSearchInactivityTimeout(ms = INACTIVITY_TIMEOUT_MS) {
  inactivityTimeoutMs = ms;
}

export function getSearchState(key) {
  return searchStates.get(key) || null;
}

export function isSearchPending(key) {
  const state = searchStates.get(key)?.state;
  return state === 'queued' || state === 'running';
}

function setSearchState(key, state, message = '') {
  if (!key) return;
  if (state) searchStates.set(key, { state, message });
  else searchStates.delete(key);
}

function notifySearchState() {
  const queueEl = document.getElementById('search-progress-queue');
  if (queueEl) {
    queueEl.textContent = searchQueue.length ? searchQueue.length + ' more queued' : '';
    queueEl.classList.toggle('hidden', !searchQueue.length);
  }
  window.syncSearchIndicators?.();
}

function getProgressBar() {
  return document.getElementById('search-progress-bar');
}

function getProgressPanel() {
  return document.getElementById('search-progress-panel');
}

function getProgressStatus() {
  return document.getElementById('search-progress-status');
}

function getProgressTitle() {
  return document.getElementById('search-progress-title');
}

function getProgressSubtitle() {
  return document.getElementById('search-progress-subtitle');
}

function getProgressActiveWrap() {
  return document.getElementById('search-progress-active-wrap');
}

function getProgressActiveList() {
  return document.getElementById('search-progress-active-list');
}

function resetProgressPanel() {
  const bar = getProgressBar();
  const status = getProgressStatus();
  const title = getProgressTitle();
  const subtitle = getProgressSubtitle();
  const activeWrap = getProgressActiveWrap();
  const activeList = getProgressActiveList();
  const cancelButton = document.getElementById('search-progress-cancel');

  if (bar) {
    bar.style.width = '0%';
    bar.classList.remove('bg-emerald-500', 'bg-red-500');
    bar.classList.add('bg-brand-500');
  }
  if (status) status.textContent = 'Preparing search…';
  if (title) title.textContent = 'Searching';
  if (subtitle) subtitle.textContent = 'Initializing…';
  if (activeWrap) activeWrap.classList.add('hidden');
  if (activeList) activeList.innerHTML = '';
  if (cancelButton) cancelButton.textContent = 'Cancel';
}

function hideProgressPanel() {
  clearTimeout(hidePanelTimer);
  hidePanelTimer = null;
  const panel = getProgressPanel();
  if (panel) panel.classList.add('hidden');
  resetProgressPanel();
}

function closeActiveStream() {
  clearTimeout(activeSearchJob?.inactivityTimer);
  activeSearchEventSource?.close();
  activeSearchEventSource = null;
}

// Stop the running search and drop the queued ones. Each gets `onError` with
// phase 'cancelled' so no caller keeps a spinner.
export function closeSearchProgress() {
  const cancelled = searchQueue.splice(0);
  if (activeSearchJob) cancelled.unshift(activeSearchJob);
  closeActiveStream();
  activeSearchJob = null;
  hideProgressPanel();
  cancelled.forEach((job) => setSearchState(job.key, null));
  notifySearchState();
  cancelled.forEach((job) => _invokeCallback(job.onError, { phase: 'cancelled', message: 'Search cancelled' }));
}

function setPhaseStyles(bar, phase) {
  bar.classList.remove('bg-brand-500', 'bg-emerald-500', 'bg-red-500');
  if (phase === 'complete') {
    bar.classList.add('bg-emerald-500');
  } else if (phase === 'error') {
    bar.classList.add('bg-red-500');
  } else {
    bar.classList.add('bg-brand-500');
  }
}

async function _invokeCallback(cb, data) {
  if (typeof cb === 'function') {
    try {
      await cb(data);
    } catch (e) {
      console.error('SSE callback error:', e);
    }
  }
}

// Settles the running job once ('complete', 'error' or 'cancelled'), then
// starts the next queued one.
function settleSearchJob(job, phase, data) {
  if (activeSearchJob !== job) return;
  closeActiveStream();
  activeSearchJob = null;

  const failed = phase === 'error';
  const warning = phase === 'complete' ? data?.warning || data?.result?.warning : '';
  const reason = failed ? String(data?.message || 'Unknown error').replace(/^Search failed: /, '') : warning || '';
  const state = failed ? 'failed' : warning ? 'partial' : null;
  setSearchState(job.key, state, reason);
  // A later successful search of the same show makes its old failure stale.
  const showKey = 'request:' + job.key?.split(':')[1];
  if (phase === 'complete' && !state && job.key && !isSearchPending(showKey)) setSearchState(showKey, null);
  if (state) {
    const notice = (failed ? 'Search failed: ' : 'Search incomplete: ') + reason;
    const status = getProgressStatus();
    if (status) status.textContent = notice;
    // With the details modal open the panel and the inline notice already say so,
    // and a toast would cover the show's buttons. A queued search replaces the panel.
    if (searchQueue.length || !document.body.classList.contains('details-modal-open')) {
      window.showToast?.((job.title ? job.title + ': ' : '') + notice);
    }
  }

  const bar = getProgressBar();
  if (bar && phase !== 'cancelled') {
    bar.style.width = '100%';
    setPhaseStyles(bar, failed ? 'error' : 'complete');
  }
  if (phase === 'complete' && !state && !data?.message) {
    const status = getProgressStatus();
    if (status) status.textContent = 'Search complete';
  }
  const button = document.getElementById('search-progress-cancel');
  if (button) button.textContent = 'Close';
  if (!searchQueue.length) {
    // A failure stays on screen until the user closes it.
    if (phase === 'cancelled') hideProgressPanel();
    else if (!state) hidePanelTimer = setTimeout(hideProgressPanel, 3000);
  }

  _invokeCallback(phase === 'complete' ? job.onComplete : job.onError, data);
  startNextSearch();
  notifySearchState();
}

// Opens the SSE stream and owns the parts every search mode shares: JSON parsing,
// complete/error finalization, connection loss and the inactivity timeout.
// `handleMessage(data, finish)` holds the per-mode message handling. It calls
// `finish('complete' | 'error', data)` on a terminal event.
function openSearchStream(job) {
  const es = new EventSource(job.url);
  activeSearchEventSource = es;

  const finish = (phase, data) => settleSearchJob(job, phase, data);
  const fail = (message) => finish('error', { phase: 'error', message });
  const armTimeout = () => {
    clearTimeout(job.inactivityTimer);
    job.inactivityTimer = setTimeout(
      () => fail('No response from the server for ' + Math.round(inactivityTimeoutMs / 1000) + ' seconds.'),
      inactivityTimeoutMs,
    );
  };

  es.onmessage = (event) => {
    if (activeSearchJob !== job) return;
    armTimeout();
    let data;
    try {
      data = JSON.parse(event.data);
    } catch {
      return;
    }
    if (data.phase !== 'heartbeat') job.handleMessage(data, finish);
  };

  es.onerror = () => {
    es.close();
    if (activeSearchJob === job) fail('Connection to the server was lost.');
  };

  armTimeout();
}

function startNextSearch() {
  if (activeSearchJob || !searchQueue.length) return;
  const job = searchQueue.shift();
  activeSearchJob = job;
  clearTimeout(hidePanelTimer);
  hidePanelTimer = null;
  setSearchState(job.key, 'running');
  resetProgressPanel();
  const panel = getProgressPanel();
  if (panel) panel.classList.remove('hidden');
  try {
    job.prepare();
    openSearchStream(job);
  } catch (error) {
    settleSearchJob(job, 'error', { phase: 'error', message: error.message });
  }
}

// Returns false when a search with the same key is already queued or running.
function enqueueSearch(job) {
  if (job.key && isSearchPending(job.key)) return false;
  searchQueue.push(job);
  setSearchState(job.key, 'queued');
  startNextSearch();
  notifySearchState();
  return true;
}

export function startSearchProgress(requestId, title, onComplete, onError) {
  const url = '/requests/' + requestId + '/search/stream';
  const prepare = () => {
    const titleEl = getProgressTitle();
    if (titleEl && title) titleEl.textContent = title;
  };
  const handleMessage = (data, finish) => {
    const bar = getProgressBar();
    const status = getProgressStatus();
    const titleEl = getProgressTitle();
    const subtitle = getProgressSubtitle();
    const activeWrap = getProgressActiveWrap();
    const activeList = getProgressActiveList();

    if (data.percent !== undefined && bar) {
      bar.style.width = data.percent + '%';
    }
    if (data.message && status) {
      status.textContent = data.message;
    }
    if (subtitle) {
      if (data.subtitle) {
        subtitle.textContent = data.subtitle;
      } else if (data.detail) {
        subtitle.textContent = data.detail;
      }
    }
    if (activeWrap && activeList && Array.isArray(data.active) && data.active.length > 0) {
      activeWrap.classList.remove('hidden');
      activeList.innerHTML = data.active
        .map(function (item) {
          return '<li class="text-xs truncate">' + window.escapeHtml(String(item)) + '</li>';
        })
        .join('');
    }
    if (title && titleEl) {
      titleEl.textContent = title;
    }

    if (data.phase) {
      if (bar) setPhaseStyles(bar, data.phase);
      switch (data.phase) {
        case 'results_updated':
          if (window.scheduleLiveDetailsRefresh) {
            window.scheduleLiveDetailsRefresh(data.request_id || requestId);
          }
          break;
        case 'complete':
        case 'error':
          finish(data.phase, data);
          break;
      }
    }
  };
  return enqueueSearch({ key: 'request:' + requestId, url, title, prepare, handleMessage, onComplete, onError });
}

export function startBulkSearchProgress(requestIds, titles, onComplete, onError, options) {
  const prepare = () => {
    const titleEl = getProgressTitle();
    if (titleEl) titleEl.textContent = 'Bulk Search';

    const activeWrap = getProgressActiveWrap();
    const activeList = getProgressActiveList();
    if (activeWrap && titles && titles.length > 0) {
      activeWrap.classList.remove('hidden');
      if (activeList) {
        activeList.innerHTML = titles
          .map(function (t) {
            return (
              '<li class="text-xs truncate" data-bulk-title="' +
              window.escapeHtml(t) +
              '">' +
              window.escapeHtml(t) +
              '</li>'
            );
          })
          .join('');
      }
    }
  };

  const params = requestIds.map(function (id) {
    return 'request_ids=' + encodeURIComponent(id);
  });
  if (options && options.searchAllPending) {
    params.push('search_all_pending=true');
  }
  const query = params.join('&');
  const url = '/requests/bulk/search/stream' + (query ? '?' + query : '');
  const handleMessage = (data, finish) => {
    const bar = getProgressBar();
    const status = getProgressStatus();
    const subtitle = getProgressSubtitle();
    const list = getProgressActiveList();

    if (data.phase === 'starting') {
      if (bar) bar.style.width = '5%';
      if (status) status.textContent = 'Starting bulk search…';
      if (subtitle && data.total) subtitle.textContent = data.total + ' request(s) queued';
    }

    if (data.phase === 'searching') {
      if (data.total && data.current !== undefined) {
        const pct = Math.round((data.current / data.total) * 100);
        if (bar) bar.style.width = pct + '%';
      }
      if (data.title && status) {
        status.textContent = 'Searched: ' + data.title;
      }
      if (subtitle && data.current !== undefined && data.total !== undefined) {
        subtitle.textContent = data.current + ' of ' + data.total;
      }
      if (list && data.title) {
        const items = list.querySelectorAll('li');
        items.forEach(function (li) {
          if (li.textContent === data.title) {
            li.classList.add('text-emerald-400');
          }
        });
      }
    }

    if (data.phase === 'complete') {
      const count = data.results ? data.results.length : 0;
      if (status) status.textContent = 'Finished — ' + count + ' request(s) processed';
      if (subtitle) subtitle.textContent = 'Done';
      finish('complete', data);
    }

    if (data.phase === 'error') {
      finish('error', data);
    }
  };
  return enqueueSearch({ key: null, url, title: 'Bulk Search', prepare, handleMessage, onComplete, onError });
}

// Cancel the running search (queued ones continue), or close a finished panel.
export function cancelActiveSearch() {
  const job = activeSearchJob;
  if (!job) {
    hideProgressPanel();
    return;
  }
  // Closing the stream also stops the server; the POST covers a proxy that
  // does not pass the disconnect on.
  if (job.cancelUrl) fetch(job.cancelUrl, { method: 'POST' }).catch(() => {});
  settleSearchJob(job, 'cancelled', { phase: 'cancelled', message: 'Search cancelled' });
}

export function startTvSearchProgress(streamUrl, title, onComplete, onError, cancelUrl = null, options = {}) {
  const prepare = () => {
    const titleEl = getProgressTitle();
    if (titleEl && title) titleEl.textContent = title;
  };

  const handleMessage = (data, finish) => {
    const bar = getProgressBar();
    const status = getProgressStatus();

    if (data.percent !== undefined && bar) {
      bar.style.width = data.percent + '%';
    }
    if (data.message && status) {
      status.textContent = data.message;
    }

    if (data.phase) {
      switch (data.phase) {
        case 'results_updated':
          if (window.scheduleLiveDetailsRefresh) {
            window.scheduleLiveDetailsRefresh(data.request_id);
          }
          break;
        case 'complete':
        case 'error':
          finish(data.phase, data);
          break;
      }
    }
  };

  return enqueueSearch({
    key: options.key || null,
    url: streamUrl,
    title,
    cancelUrl,
    prepare,
    handleMessage,
    onComplete,
    onError,
  });
}

export function updateRequestRow(requestId, result) {
  const row = document.querySelector('tr[data-request-id="' + requestId + '"]');
  if (!row) return;

  const status = result.status || '';
  const badgeCell = row.querySelector('td > .badge');
  if (badgeCell) {
    badgeCell.classList.remove('badge-green', 'badge-yellow', 'badge-blue', 'badge-red', 'badge-gray');
    switch (status) {
      case 'completed':
        badgeCell.classList.add('badge-green');
        break;
      case 'staged':
      case 'pending':
        badgeCell.classList.add('badge-yellow');
        break;
      case 'downloading':
        badgeCell.classList.add('badge-blue');
        break;
      case 'failed':
        badgeCell.classList.add('badge-red');
        break;
      default:
        badgeCell.classList.add('badge-gray');
        break;
    }
    badgeCell.textContent = status;
  }

  const searchButtons = row.querySelectorAll('[data-search-action="true"]');
  searchButtons.forEach(function (btn) {
    btn.disabled = false;
  });

  row.setAttribute('data-status', status);
}

Object.assign(window, {
  getSearchState,
  isSearchPending,
  closeSearchProgress,
  cancelActiveSearch,
  startSearchProgress,
  startBulkSearchProgress,
  startTvSearchProgress,
  updateRequestRow,
});
