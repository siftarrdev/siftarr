// @ts-nocheck
// Dashboard Core Module - Tab navigation, utilities, and global state
// ====================================================================

import { dashboardState } from '/static/js/dashboard/core/state.js';

const checkboxRangeAnchors = new Map();

// Utility functions
export function escapeHtml(value) {
  return String(value ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

/**
 * POST form data as JSON-accepting fetch. On a 409 with `detail.warnings`, ask the user
 * to confirm each prompt, append `confirm_<code>=true` for the confirmed codes, and
 * re-POST once. `buildPrompts` maps the server warnings to dialog prompts.
 * Returns `cancelled: true` (no retry) when the user declines any prompt.
 */
export async function postWithConfirm(url, formData, buildPrompts) {
  const post = () => fetch(url, { method: 'POST', headers: { Accept: 'application/json' }, body: formData });
  let response = await post();
  if (response.status === 409) {
    const conflict = await response.json().catch(() => null);
    const codes = new Set();
    for (const { code, ...prompt } of buildPrompts(conflict?.detail?.warnings || [])) {
      const title = WARNING_TITLES[code] || 'Please confirm';
      if (!(await window.siftarrConfirm({ title, ...prompt }))) return { response, cancelled: true };
      if (code) codes.add(code);
    }
    codes.forEach((code) => formData.append(`confirm_${code}`, 'true'));
    response = await post();
  }
  return { response, cancelled: false };
}

const WARNING_TITLES = {
  identity: 'Title may not match',
  rules: 'Release fails current rules',
  seeders: 'Low seeder count',
  rejected: 'Release was rejected before',
};

/** One prompt per warning: its message, then the question. */
export function promptEachWarning(question, confirmLabel) {
  return (warnings) =>
    warnings.map((warning) => ({ message: `${warning.message}\n\n${question}`, confirmLabel, code: warning.code }));
}

/** Fetch the current page HTML and parse it, or return null when the request fails. */
export async function fetchPageDoc() {
  const response = await fetch(window.location.pathname, { headers: { Accept: 'text/html' } });
  if (!response.ok) return null;
  return new DOMParser().parseFromString(await response.text(), 'text/html');
}

export function setActiveTab(tabName) {
  const url = new URL(window.location);
  url.searchParams.set('tab', tabName);
  window.history.replaceState({}, '', url);
}

export function showTab(tabName) {
  const content = document.getElementById('content-' + tabName);
  const tab = document.getElementById('tab-' + tabName);
  if (!content || !tab) {
    showTab('pending');
    return;
  }
  closeRequestDetails();
  document.querySelectorAll('.tab-content').forEach((el) => el.classList.add('hidden'));
  document.querySelectorAll('.tab-button').forEach((el) => {
    el.classList.remove('border-brand-500', 'text-brand-400');
    el.classList.add('border-transparent', 'text-gray-500');
  });
  content.classList.remove('hidden');
  tab.classList.remove('border-transparent', 'text-gray-500');
  tab.classList.add('border-brand-500', 'text-brand-400');
  tab.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
  setActiveTab(tabName);
  if (tabName === 'staged') {
    if (window.refreshStagedTabData) window.refreshStagedTabData();
    if (window._stopStagedStatusPoll) window._stopStagedStatusPoll();
  } else if (tabName === 'downloading') {
    if (window.refreshDownloadingTabData) window.refreshDownloadingTabData();
    if (window._startStagedStatusPoll) window._startStagedStatusPoll();
  } else {
    if (window._stopStagedStatusPoll) window._stopStagedStatusPoll();
  }
}

export function setPoster(posterUrl, titleText) {
  const poster = document.getElementById('request-details-poster');
  const fallback = document.getElementById('request-details-poster-fallback');
  if (!poster || !fallback) return;

  poster.onerror = () => {
    poster.classList.add('hidden');
    poster.removeAttribute('src');
    fallback.textContent = 'Poster could not be loaded';
    fallback.classList.remove('hidden');
  };

  if (posterUrl) {
    poster.src = posterUrl;
    poster.alt = titleText;
    // Only toggle visibility + src/alt so the responsive classes authored in
    // the template (w-14 aspect-[2/3] ... lg:w-full) survive across both the
    // mobile header-card and the desktop rail. Resetting className would
    // clobber the responsive breakpoints.
    poster.classList.remove('hidden');
    fallback.classList.add('hidden');
    return;
  }

  poster.classList.add('hidden');
  poster.removeAttribute('src');
  poster.alt = 'No poster available';
  fallback.textContent = 'No poster available';
  fallback.classList.remove('hidden');
}

export function getVisibleRequests() {
  const activeTabContent = document.querySelector('.tab-content:not(.hidden)');
  if (!activeTabContent) return [];
  const isDisplayed = (element) => {
    if (element.style.display === 'none') return false;
    let current = element;
    while (current && current !== activeTabContent.parentElement) {
      if (window.getComputedStyle(current).display === 'none') return false;
      current = current.parentElement;
    }
    return true;
  };
  const seen = new Set();
  return Array.from(activeTabContent.querySelectorAll('[data-request-id]'))
    .filter((item) => isDisplayed(item))
    .map((item) => ({
      id: parseInt(item.getAttribute('data-request-id')),
      title:
        item.querySelector('[data-card-title]')?.textContent?.trim() ||
        item.querySelector('td:nth-child(2), td:first-child')?.textContent?.trim() ||
        item.dataset.title ||
        'Unknown',
    }))
    .filter((item) => {
      if (!item.id || seen.has(item.id)) return false;
      seen.add(item.id);
      return true;
    });
}

export function refreshDetailsNavigationContext() {
  const modal = document.getElementById('request-details-modal');
  if (!modal || modal.classList.contains('hidden')) return;

  window.visibleRequests = window.getVisibleRequests();
  window.currentDetailsIndex = window.visibleRequests.findIndex((r) => r.id === window.currentRequestId);
  window.updateNavigationButtons();
}

export function updateNavigationButtons() {
  const prevBtn = document.getElementById('details-prev-btn');
  const nextBtn = document.getElementById('details-next-btn');
  const position = document.getElementById('details-position');
  if (!prevBtn || !nextBtn || !position) return;

  // Mobile bottom-bar prev/next set (guarded so desktop-only contexts work).
  const prevBtnMobile = document.getElementById('details-prev-btn-mobile');
  const nextBtnMobile = document.getElementById('details-next-btn-mobile');
  const positionMobile = document.getElementById('details-position-mobile');

  const total = window.visibleRequests.length;
  if (total === 0) {
    const emptyPosition = '- of -';
    position.textContent = emptyPosition;
    if (positionMobile) positionMobile.textContent = emptyPosition;
    prevBtn.disabled = true;
    nextBtn.disabled = true;
    prevBtn.title = 'No items';
    nextBtn.title = 'No items';
    if (prevBtnMobile) prevBtnMobile.disabled = true;
    if (nextBtnMobile) nextBtnMobile.disabled = true;
    return;
  }

  const currentIndex = window.currentDetailsIndex;
  const positionText = currentIndex >= 0 ? `${currentIndex + 1} of ${total}` : `- of ${total}`;
  position.textContent = positionText;
  if (positionMobile) positionMobile.textContent = positionText;

  const prevIndex = currentIndex >= 0 ? (currentIndex - 1 + total) % total : total - 1;
  const nextIndex = currentIndex >= 0 ? (currentIndex + 1) % total : 0;

  const prevTitle = `← ${window.visibleRequests[prevIndex].title} (wraps around)`;
  const nextTitle = `${window.visibleRequests[nextIndex].title} → (wraps around)`;

  prevBtn.disabled = false;
  nextBtn.disabled = false;
  prevBtn.title = prevTitle;
  nextBtn.title = nextTitle;
  if (prevBtnMobile) {
    prevBtnMobile.disabled = false;
    prevBtnMobile.title = prevTitle;
  }
  if (nextBtnMobile) {
    nextBtnMobile.disabled = false;
    nextBtnMobile.title = nextTitle;
  }
}

export function navigateDetails(direction) {
  const total = window.visibleRequests.length;
  if (total === 0) return;

  if (window.currentDetailsIndex < 0) {
    window.currentDetailsIndex = direction < 0 ? total - 1 : 0;
  } else {
    window.currentDetailsIndex = (window.currentDetailsIndex + direction + total) % total;
  }
  const targetRequest = window.visibleRequests[window.currentDetailsIndex];
  if (targetRequest) {
    window.openRequestDetails(targetRequest.id, window.currentDetailsIndex);
  }
}

export function closeRequestDetails() {
  if (window.cancelLiveDetailsRefresh) window.cancelLiveDetailsRefresh();
  window.activeDetailsRequestId = null;
  window.detailsLoadToken = (window.detailsLoadToken || 0) + 1;
  document.getElementById('request-details-modal').classList.add('hidden');
  document.body.classList.remove('details-modal-open');
}

function isRangeSelectableCheckboxVisible(checkbox) {
  const item = checkbox.closest('tr, [data-request-id], [data-torrent-id]');
  if (!item || item.style.display === 'none') return !item;
  let current = item;
  while (current && current !== document.body.parentElement) {
    if (window.getComputedStyle(current).display === 'none') return false;
    current = current.parentElement;
  }
  return true;
}

function getCheckboxRangeKey(checkbox, selector) {
  const scope = checkbox.closest('table') || checkbox.closest('form') || document;
  if (scope.id) return `${selector}:${scope.id}`;
  return selector;
}

function getVisibleCheckboxRange(checkbox, selector) {
  const scope = checkbox.closest('table') || checkbox.closest('form') || document;
  return Array.from(scope.querySelectorAll(selector)).filter(isRangeSelectableCheckboxVisible);
}

export function bindCheckboxRangeSelection(selector) {
  document.querySelectorAll(selector).forEach((checkbox) => {
    if (checkbox.dataset.checkboxRangeBound === 'true') return;
    checkbox.dataset.checkboxRangeBound = 'true';
    checkbox.addEventListener('click', (event) => {
      event.stopPropagation();

      const current = event.currentTarget;
      const key = getCheckboxRangeKey(current, selector);
      const visibleCheckboxes = getVisibleCheckboxRange(current, selector);
      const currentIndex = visibleCheckboxes.indexOf(current);
      const anchor = checkboxRangeAnchors.get(key);
      const anchorIndex = anchor ? visibleCheckboxes.indexOf(anchor) : -1;

      if (event.shiftKey && currentIndex >= 0 && anchorIndex >= 0) {
        const start = Math.min(anchorIndex, currentIndex);
        const end = Math.max(anchorIndex, currentIndex);
        visibleCheckboxes.slice(start, end + 1).forEach((rangeCheckbox) => {
          rangeCheckbox.checked = current.checked;
        });
      }

      checkboxRangeAnchors.set(key, current);
    });
  });
}

/**
 * Refresh the currently visible tab's content by fetching fresh HTML from the server.
 * Preserves text filter, media filter, and sort state.
 * Also updates stat cards.
 */
export async function refreshCurrentTabContent() {
  const activeTabEl = document.querySelector('.tab-content:not(.hidden)');
  if (!activeTabEl) return;
  const tabName = activeTabEl.id.replace('content-', '');

  const restore = window.saveTabState(tabName);
  try {
    const doc = await fetchPageDoc();
    if (!doc) return;

    // Update tab content. The manual search tab is filled client-side, so the
    // server markup would wipe its query and results.
    const newTabContent = tabName === 'search' ? null : doc.getElementById('content-' + tabName);
    if (newTabContent) {
      activeTabEl.innerHTML = newTabContent.innerHTML;
    }

    // Update stat cards
    const statsContainer = document.querySelector('[data-dashboard-stat-cards]');
    const newStatsContainer = doc.querySelector('[data-dashboard-stat-cards]');
    if (statsContainer && newStatsContainer) {
      statsContainer.innerHTML = newStatsContainer.innerHTML;
    }

    restore();

    // Re-bind selection handlers if applicable
    if (tabName === 'staged') {
      if (window.bindStagedSelectionHandlers) {
        window.bindStagedSelectionHandlers();
      }
      const stagedSelectAll = document.getElementById('staged-select-all');
      if (stagedSelectAll && window.bindSelectAll) {
        window.bindSelectAll(stagedSelectAll, '.staged-torrent-checkbox');
      }
    }
    if (tabName === 'active' || tabName === 'pending') {
      const selectAll = document.getElementById(tabName === 'active' ? 'active-select-all' : 'pending-select-all');
      const checkboxSelector = tabName === 'active' ? '.active-request-checkbox' : '.pending-request-checkbox';
      if (selectAll && window.bindSelectAll) {
        window.bindSelectAll(selectAll, checkboxSelector);
      }
      if (tabName === 'pending' && window.bindCheckboxRangeSelection) {
        window.bindCheckboxRangeSelection(checkboxSelector);
      }
    }
  } catch (err) {
    console.error('Failed to refresh tab content:', err);
  }
}

// Temporary adapter for untouched modules and HTML event handlers.
export function installCoreCompatibility() {
  Object.keys(dashboardState).forEach((key) => {
    Object.defineProperty(window, key, {
      configurable: true,
      enumerable: true,
      get: () => dashboardState[key],
      set: (value) => {
        dashboardState[key] = value;
      },
    });
  });

  Object.assign(window, {
    showTab,
    closeRequestDetails,
    navigateDetails,
    escapeHtml,
    setActiveTab,
    setPoster,
    getVisibleRequests,
    refreshDetailsNavigationContext,
    updateNavigationButtons,
    refreshCurrentTabContent,
    bindCheckboxRangeSelection,
  });
}

installCoreCompatibility();
