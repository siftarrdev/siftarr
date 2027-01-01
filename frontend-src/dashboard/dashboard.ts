// @ts-nocheck
// Dashboard Main Entry Point
// ==========================
// This file imports all dashboard modules and initializes the application.

// dashboard.html maps these stable specifiers to versioned URLs. Import maps
// make the entry and every child share the server-provided static revision.
import '/static/js/dashboard/core.js';
import '/static/js/dashboard/releases.js';
import '/static/js/dashboard/filters.js';
import '/static/js/dashboard/details.js';
import '/static/js/dashboard/staged.js';
import '/static/js/dashboard/download_health.js';
import '/static/js/dashboard/modals.js';
import '/static/js/dashboard/search_sse.js';
import { initManualSearch } from '/static/js/dashboard/manual_search.js';
import { ColumnResizer } from '/static/js/dashboard/core/column-resizer.js';

// Initialize on DOM ready
function initDashboard() {
  window.initDownloadHealth?.();
  initManualSearch();
  // Initialize column resizer
  const columnResizer = new ColumnResizer();

  // Re-attach resize handles after a tab's markup is replaced wholesale
  // (refreshStagedTabData / refreshDownloadingTabData swap innerHTML, which
  // discards the previous handles and their listeners).
  window.reinitColumnResizer = () => columnResizer.attachHandles();

  // Set initial tab from URL
  const initialTab = new URLSearchParams(window.location.search).get('tab');
  if (initialTab && document.getElementById('content-' + initialTab) && document.getElementById('tab-' + initialTab)) {
    window.showTab(initialTab);
  }

  // Apply initial filters
  if (window.filterTable) {
    window.filterTable();
  }

  // Delegate filter events because tab refreshes replace filter inputs.
  const activeSelectAll = document.getElementById('active-select-all');
  const pendingSelectAll = document.getElementById('pending-select-all');

  document.addEventListener('input', (event) => {
    if (event.target?.id === 'release-filter-input') window.filterReleaseCards();
    else window.filterTabByInput(event.target?.id);
  });

  // Bind select all checkboxes
  window.bindSelectAll(activeSelectAll, '.active-request-checkbox');
  window.bindSelectAll(pendingSelectAll, '.pending-request-checkbox');
  window.bindCheckboxRangeSelection('.pending-request-checkbox');
  const stagedSelectAll = document.getElementById('staged-select-all');
  window.bindSelectAll(stagedSelectAll, '.staged-torrent-checkbox');
  window.bindStagedSelectionHandlers();

  if (document.getElementById('unreleased-requests-table')) {
    window.sortTable('unreleased', 'releasedate');
  }

  // Bind sort handlers to the full sortable header cell. This keeps sorting reliable
  // when users click header padding, labels, or sort indicators, while leaving the
  // column resize handle reserved for resizing only.
  document.addEventListener('click', (e) => {
    if (e.target.closest('.resize-handle')) return;
    const th = e.target.closest('th[data-table][data-sort]');
    if (!th) return;
    const sortKey = th.dataset.sort === 'ovstatus' ? 'ovrank' : th.dataset.sort;
    window.sortTable(th.dataset.table, sortKey);
  });

  // Keep Tab inside the details modal, or inside its Activity overlay.
  function trapDetailsFocus(e) {
    const stacked = ['deny-modal', 'replace-modal', 'seerr-available-modal', 'large-tv-search-modal'].some(
      (id) => document.getElementById(id)?.classList.contains('hidden') === false,
    );
    if (stacked) return;
    const root = document.getElementById(window.isActivityPanelOpen?.() ? 'activity-panel' : 'request-details-panel');
    if (!root) return;
    const items = Array.from(
      root.querySelectorAll('a[href], button, input, select, textarea, summary, [tabindex]:not([tabindex="-1"])'),
    ).filter((el) => !el.disabled && el.tabIndex >= 0 && el.getClientRects().length);
    if (!items.length) return;
    const first = items[0];
    const last = items[items.length - 1];
    const inside = root.contains(document.activeElement);
    if (e.shiftKey && (!inside || document.activeElement === first || document.activeElement === root)) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && (!inside || document.activeElement === last)) {
      e.preventDefault();
      first.focus();
    }
  }

  // Keyboard navigation for details modal
  document.addEventListener('keydown', (e) => {
    const modal = document.getElementById('request-details-modal');
    const largeTvSearchModal = document.getElementById('large-tv-search-modal');
    if (e.key === 'Escape' && largeTvSearchModal && !largeTvSearchModal.classList.contains('hidden')) {
      window.chooseLargeTvSearch('none');
      return;
    }
    const seerrModal = document.getElementById('seerr-available-modal');
    if (e.key === 'Escape' && seerrModal && !seerrModal.classList.contains('hidden')) {
      window.closeSeerrAvailableModal();
      return;
    }
    if (modal.classList.contains('hidden')) return;
    if (e.key === 'Tab') {
      trapDetailsFocus(e);
    } else if (e.key === 'Escape') {
      const dropdown = document.getElementById('tv-search-scope-menu');
      if (dropdown && !dropdown.classList.contains('hidden')) {
        window.closeTvSearchScopeMenu();
        return;
      }
      // The Activity overlay is dismissed first so Escape does not close
      // the whole modal out from under an open panel.
      if (window.isActivityPanelOpen && window.isActivityPanelOpen()) {
        window.closeActivityPanel();
        return;
      }
      window.closeRequestDetails();
    } else if (e.target?.closest?.('input, select, textarea')) {
      return;
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault();
      window.navigateDetails(-1);
    } else if (e.key === 'ArrowRight') {
      e.preventDefault();
      window.navigateDetails(1);
    }
  });

  // Close TV search dropdown on outside click
  document.addEventListener('click', (e) => {
    const dropdown = document.getElementById('tv-search-scope-menu');
    const wrapper = document.getElementById('request-details-tv-search-btn');
    if (dropdown && !dropdown.classList.contains('hidden') && wrapper && !wrapper.contains(e.target)) {
      window.closeTvSearchScopeMenu();
    }
  });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initDashboard);
} else {
  initDashboard();
}
