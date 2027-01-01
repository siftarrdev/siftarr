// @ts-nocheck
// Dashboard Releases Module - Release card rendering and search actions
// ====================================================================

import { escapeHtml, postWithConfirm, promptEachWarning } from './core.js';
import { dashboardState } from './core/state.js';
import { getSearchState } from './search_sse.js';

function renderAnnotation(value, toneClass = 'text-gray-400', dataAttr = '') {
  if (!value) return '';
  return `<span class="${toneClass}" ${dataAttr}>${escapeHtml(value)}</span>`;
}

export function renderSearchLoadingState(message) {
  return (
    '<div class="dashboard-search-loading" role="status" aria-live="polite">' +
    '<svg class="animate-spin h-4 w-4 shrink-0" aria-hidden="true" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24"><circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle><path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path></svg>' +
    '<span>' +
    escapeHtml(message) +
    '</span>' +
    '</div>'
  );
}

export function renderMovieSearchLoadingState() {
  return (
    '<div class="dashboard-details-search-loading" role="status" aria-live="polite">' +
    '<div class="flex items-start gap-3">' +
    '<svg class="animate-spin h-5 w-5 shrink-0 text-blue-300 mt-0.5" aria-hidden="true" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24"><circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle><path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path></svg>' +
    '<div>' +
    '<div class="text-sm font-semibold text-white">Searching movie torrents</div>' +
    '<div class="mt-1 text-xs text-blue-200/90">Checking indexers now. Results will appear here when the search completes.</div>' +
    '</div>' +
    '</div>' +
    '</div>'
  );
}

function releaseAnnotationTone(release, field) {
  const matches = Array.isArray(release.matches) ? release.matches : [];
  const fieldValue = String(release[field] || (field === 'group' ? release.release_group : '') || '').toLowerCase();
  const fieldTokens =
    {
      size: ['size'],
      resolution: ['resolution', 'quality', fieldValue].filter(Boolean),
      codec: ['codec', fieldValue].filter(Boolean),
      group: ['group', 'release group', fieldValue].filter(Boolean),
      indexer: ['indexer', 'uploader', fieldValue].filter(Boolean),
    }[field] || [field, fieldValue].filter(Boolean);
  const relevantMatches = matches.filter((match) => {
    const ruleType = String(match.rule_type || '').toLowerCase();
    const effect = String(match.effect || '').toLowerCase();
    if (field === 'size' && (ruleType === 'size_limit' || effect === 'size_limit')) return true;
    const ruleName = String(match.rule_name || '').toLowerCase();
    return fieldTokens.some((token) => token && ruleName.includes(token));
  });
  if (
    relevantMatches.some((match) => match.matched === true && String(match.effect || '').toLowerCase() === 'disallow')
  ) {
    return 'text-red-400';
  }
  if (
    field === 'size' &&
    relevantMatches.some(
      (match) => match.matched === false && String(match.effect || '').toLowerCase() === 'size_limit',
    )
  ) {
    return 'text-red-400';
  }
  if (
    relevantMatches.some(
      (match) => match.matched === true && ['allow', 'size_limit'].includes(String(match.effect || '').toLowerCase()),
    )
  ) {
    return 'text-emerald-400';
  }
  if (matches.length > 0) {
    return 'text-gray-400';
  }
  const isSizeFailure =
    !release.passed &&
    typeof release.rejection_reason === 'string' &&
    release.rejection_reason.toLowerCase().startsWith('size ');
  if (field === 'size') {
    if (isSizeFailure) return 'text-red-400';
    if (release.size_passed === true) return 'text-emerald-400';
    return 'text-gray-400';
  }
  if (field === 'resolution') {
    return release[field] ? 'text-emerald-400' : 'text-gray-400';
  }
  if (field === 'codec') {
    const codec = String(release.codec || '').toLowerCase();
    return /(av1|265)/.test(codec) ? 'text-emerald-400' : 'text-gray-400';
  }
  return 'text-gray-400';
}

export function formatRelativePublishAge(publishDate) {
  if (!publishDate) return '';

  const publishedAt = new Date(publishDate);
  if (Number.isNaN(publishedAt.getTime())) return '';

  const diffMs = Date.now() - publishedAt.getTime();
  if (diffMs < 0) return 'In the future';

  const minutes = Math.floor(diffMs / 60000);
  if (minutes < 60) return minutes <= 1 ? '1 minute ago' : `${minutes} minutes ago`;

  const hours = Math.floor(minutes / 60);
  if (hours < 24) return hours === 1 ? '1 hour ago' : `${hours} hours ago`;

  const days = Math.floor(hours / 24);
  if (days < 30) return days === 1 ? '1 day ago' : `${days} days ago`;

  const months = Math.floor(days / 30);
  if (months < 12) return months === 1 ? '1 month ago' : `${months} months ago`;

  const years = Math.floor(days / 365);
  return years === 1 ? '1 year ago' : `${years} years ago`;
}

// Condense a backend rejection reason into a few words for the end of the meta
// line. The offending value itself is already highlighted red in that line, so
// the verdict only needs to name the limit that was breached.
function summarizeRejectionReason(reason) {
  const text = String(reason || '').trim();
  if (!text) return 'rejected';

  const patterns = [
    [/^Size\s+\S+\s+\S+\s+above maximum\s+(.+)$/i, 'size over $1'],
    [/^Size\s+\S+\s+\S+\s+below minimum\s+(.+)$/i, 'size under $1'],
    [/^Matched exclusion pattern:\s*(.+)$/i, 'excluded by $1'],
    [/^No requirement patterns matched$/i, 'no required match'],
  ];
  for (const [pattern, replacement] of patterns) {
    if (pattern.test(text)) {
      return 'rejected: ' + text.replace(pattern, replacement);
    }
  }

  // Unknown reason: keep it, lower-cased and clipped so one long sentence
  // cannot push the rest of the meta line off the row.
  const compact = text.charAt(0).toLowerCase() + text.slice(1);
  return 'rejected: ' + (compact.length > 48 ? compact.slice(0, 47).trimEnd() + '…' : compact);
}

function renderRejectionVerdict(release) {
  const summary = summarizeRejectionReason(release.rejection_reason);
  const fullReason = release.rejection_reason ? escapeHtml(release.rejection_reason) : '';
  const titleAttr = fullReason ? ' title="' + fullReason + '"' : '';
  return (
    '<span class="font-semibold text-red-400"' +
    titleAttr +
    ' data-release-rejection="true">' +
    escapeHtml(summary) +
    '</span>'
  );
}

const RELEASE_ACTION_ICONS = {
  stage:
    '<svg class="h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 14h4l2 3h4l2-3h4v5H4zM12 4v9m-4-4 4 4 4-4"/></svg>',
  approve:
    '<svg class="h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 4v11m-4-4 4 4 4-4M5 19h14"/></svg>',
  reject:
    '<svg class="h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 6l12 12M18 6 6 18"/></svg>',
  search:
    '<svg class="h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true"><circle cx="10.5" cy="10.5" r="6.5" stroke-width="2"/><path stroke-linecap="round" stroke-width="2" d="m15.5 15.5 4 4"/></svg>',
};

const RELEASE_ACTION_CLASSES = {
  stage: 'border-blue-500/60 bg-blue-950/40 text-blue-300 hover:border-blue-400 hover:bg-blue-600 hover:text-white',
  approve:
    'border-emerald-500/60 bg-emerald-950/40 text-emerald-300 hover:border-emerald-400 hover:bg-emerald-600 hover:text-white',
  reject: 'border-red-500/60 bg-red-950/40 text-red-300 hover:border-red-400 hover:bg-red-700 hover:text-white',
  search:
    'border-violet-500/60 bg-violet-950/40 text-violet-300 hover:border-violet-400 hover:bg-violet-700 hover:text-white',
};

function renderIconAction(kind, label, attrs = '', disabled = false) {
  const disabledAttrs = disabled ? ' disabled aria-disabled="true"' : '';
  const disabledClasses = disabled ? ' opacity-35 cursor-not-allowed' : '';
  return (
    '<button type="button" aria-label="' +
    escapeHtml(label) +
    '" title="' +
    escapeHtml(label) +
    '" class="tap inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border transition-colors ' +
    RELEASE_ACTION_CLASSES[kind] +
    disabledClasses +
    '"' +
    disabledAttrs +
    attrs +
    '>' +
    RELEASE_ACTION_ICONS[kind] +
    '</button>'
  );
}

// Render a release card in the calm, score-first layout. Movie list items wrap
// the row in `<li>`; TV episode buckets (Phase 3) pass `{ bucket: true }` to
// render a bordered `<div>` variant with tighter spacing. Both variants share
// the score gutter + title/meta body + a single right-aligned action. Staged
// (active selection) cards carry inline Approve + Discard; conflicting siblings
// show Replace; passed releases show Stage; rejected releases dim and inline the
// rejection reason as the meta line, with a Force action.
export function renderReleaseCard(release, requestId, options = {}) {
  const bucket = !!(options && options.bucket);
  const releaseScope = release.target_scope || {};
  const isScopedEpisodeRelease = releaseScope.type === 'single_episode';
  const activeStagedTorrent = release.active_staged_torrent || null;
  const conflictsActiveSelection = !!release.conflicts_active_selection;
  const hasActiveStagedSelection = window.siftarrStagingModeEnabled && conflictsActiveSelection;
  const isActiveSelection =
    !!release.is_active_selection ||
    !!(
      !isScopedEpisodeRelease &&
      hasActiveStagedSelection &&
      activeStagedTorrent &&
      release.title === activeStagedTorrent.title
    );
  const activeSelectionMode = window.siftarrStagingModeEnabled && isActiveSelection;
  const rejected = release.passed === false;

  const scoreColor = release.passed ? 'text-emerald-400' : 'text-gray-200';
  const gutterWidth = bucket ? 'w-8' : 'w-10';
  const scoreSize = bucket ? 'text-base' : 'text-xl';
  const scoreGutter =
    '<div class="shrink-0 ' +
    gutterWidth +
    ' text-right"><div class="' +
    scoreSize +
    ' font-bold ' +
    scoreColor +
    ' tabular-nums leading-none">' +
    escapeHtml(String(release.score ?? 0)) +
    '</div></div>';

  const stagedBadge = activeSelectionMode
    ? '<span class="inline-flex items-center rounded-full px-2 py-0.5 text-[10px] font-medium bg-cyan-900/60 text-cyan-300 ring-1 ring-inset ring-cyan-700/40">Staged</span>'
    : '';
  const titleText = escapeHtml(release.title);
  // Long release titles wrap in full at <lg, where the end of the name (quality,
  // group) matters, and truncate on desktop with the full name on hover.
  const RELEASE_TITLE_CLASS = 'text-[13px] leading-snug text-white font-medium overflow-wrap-anywhere lg:truncate';
  const titleHtml = stagedBadge
    ? '<div class="flex items-center gap-2 flex-wrap mb-0.5"><span class="min-w-0 ' +
      RELEASE_TITLE_CLASS +
      '" title="' +
      titleText +
      '">' +
      titleText +
      '</span>' +
      stagedBadge +
      '</div>'
    : '<div class="' + RELEASE_TITLE_CLASS + '" title="' + titleText + '">' + titleText + '</div>';

  // Rejected releases keep their full meta line — the annotation tones already
  // turn the offending value red (see `releaseAnnotationTone`), so the line
  // stays useful for comparison — and gain a short red verdict at the end.
  // The untrimmed reason lives in the `title` for the full detail.
  const metaParts = [
    renderAnnotation(
      release.resolution,
      releaseAnnotationTone(release, 'resolution'),
      'data-release-resolution="true"',
    ),
    renderAnnotation(release.codec, releaseAnnotationTone(release, 'codec'), 'data-release-codec="true"'),
    renderAnnotation(release.size, releaseAnnotationTone(release, 'size'), 'data-release-size="true"'),
    release.seeders != null
      ? '<span class="' +
        (Number(release.seeders) === 0 ? 'font-bold text-red-400' : '') +
        '">' +
        escapeHtml(String(release.seeders)) +
        ' seeders</span>'
      : '',
    release.files != null
      ? '<span data-release-files="true">' +
        escapeHtml(String(release.files)) +
        ' file' +
        (release.files === 1 ? '' : 's') +
        '</span>'
      : '',
    release.indexer ? renderAnnotation(release.indexer, 'text-gray-500', 'data-release-indexer="true"') : '',
    rejected ? renderRejectionVerdict(release) : '',
  ].filter(Boolean);
  const metaHtml = metaParts.length
    ? '<div class="text-[11px] leading-tight text-gray-400 flex items-center gap-1 lg:gap-1.5 flex-wrap">' +
      metaParts.join('<span class="text-gray-600">·</span>') +
      '</div>'
    : '';

  const coverageHtml = !rejected && options.coverageHtml ? options.coverageHtml : '';
  // `basis-[70%]` lets the action button reflow onto its own line at narrow
  // widths instead of squeezing the title down to a few characters.
  const bodyHtml =
    '<div class="min-w-0 flex-1 basis-[70%] lg:basis-auto">' + titleHtml + metaHtml + coverageHtml + '</div>';

  const storedReleaseId = release.stored_release_id || release.id;
  const formAction = storedReleaseId
    ? '/requests/' + requestId + '/releases/' + storedReleaseId + '/use'
    : '/requests/' + requestId + '/manual-release/use';
  const disableAction = !(release.download_url || release.magnet_url);
  const manualDataJson = storedReleaseId
    ? '{}'
    : escapeHtml(
        JSON.stringify({
          title: release.title || '',
          size: release.size_bytes ?? 0,
          // An unknown count is left out, not sent as 0.
          ...(release.seeders != null && { seeders: release.seeders }),
          leechers: release.leechers ?? 0,
          indexer: release.indexer || '',
          download_url: release.download_url || '',
          magnet_url: release.magnet_url || '',
          info_hash: release.info_hash || '',
          publish_date: release.publish_date || '',
          resolution: release.resolution || '',
          codec: release.codec || '',
          release_group: release.release_group || '',
        }),
      );
  const stageScopeJson = escapeHtml(JSON.stringify(releaseScope || {}));
  const actionTitle = window.siftarrStagingModeEnabled
    ? isActiveSelection
      ? 'This torrent is already the active staged selection.'
      : hasActiveStagedSelection
        ? 'Replace the active staged torrent with this selection.'
        : 'Stage this torrent for review and approval.'
    : 'Send this torrent to qBittorrent.';

  let actionHtml;
  const releaseUseAttrs =
    ' data-stage-url="' +
    escapeHtml(formAction) +
    '" data-stage-fields="' +
    manualDataJson +
    '" data-stage-scope="' +
    stageScopeJson +
    '"';
  if (activeSelectionMode && activeStagedTorrent && activeStagedTorrent.id) {
    const stagedId = activeStagedTorrent.id;
    actionHtml =
      '<div class="ml-auto flex items-center gap-1.5 shrink-0">' +
      renderIconAction('stage', 'Already staged for review', '', true) +
      // An approved torrent is downloading: it can no longer be approved or rejected.
      (activeStagedTorrent.status === 'approved'
        ? ''
        : renderIconAction(
            'approve',
            'Approve and download now',
            ' onclick="inlineStagedAction(\'/staged/' + stagedId + '/approve\', this)"',
          ) +
          renderIconAction(
            'reject',
            'Reject staged release',
            ' onclick="inlineStagedAction(\'/staged/' + stagedId + '/discard\', this)"',
          )) +
      '</div>';
  } else {
    const stageLabel = !window.siftarrStagingModeEnabled
      ? 'Staging mode is disabled'
      : disableAction
        ? 'No download source available'
        : actionTitle;
    const rejectDisabled = !storedReleaseId || rejected;
    const rejectLabel = rejected
      ? 'Release is rejected'
      : storedReleaseId
        ? 'Reject this release'
        : 'Only stored releases can be rejected';
    actionHtml =
      '<div class="ml-auto flex items-center gap-1.5 shrink-0">' +
      renderIconAction(
        'stage',
        stageLabel,
        releaseUseAttrs + ' onclick="stageRelease(this)"',
        disableAction || !window.siftarrStagingModeEnabled,
      ) +
      renderIconAction(
        'approve',
        disableAction ? 'No download source available' : 'Approve and download now',
        releaseUseAttrs + ' onclick="approveRelease(this)"',
        disableAction,
      ) +
      renderIconAction(
        'reject',
        rejectLabel,
        rejectDisabled ? '' : ' onclick="rejectRelease(this, ' + requestId + ', ' + storedReleaseId + ')"',
        rejectDisabled,
      ) +
      '</div>';
  }

  if (bucket) {
    // Staged cards are a recessed dark box: the fill alone separates them
    // from the row behind, so they carry no outline. Unstaged cards keep the
    // quiet border because they sit on the same tone as their container.
    const outerClass = activeSelectionMode
      ? 'rounded-xl bg-surface-950'
      : 'rounded-xl border border-gray-700/40 bg-surface-800';
    // Compact rows: an episode drawer often lists a dozen candidates, so the
    // card is padded just enough to stay readable (title + meta on two tight
    // lines) without turning the drawer into a scroll marathon.
    return (
      '<div class="' +
      outerClass +
      (rejected ? ' opacity-60' : '') +
      ' px-2.5 py-2 flex flex-wrap items-start gap-2 lg:px-3 lg:gap-3 lg:flex-nowrap lg:items-center lg:gap-3.5">' +
      scoreGutter +
      bodyHtml +
      actionHtml +
      '</div>'
    );
  }

  const outerClass = activeSelectionMode ? 'bg-cyan-950/20 border-b border-gray-700/60' : 'hover:bg-surface-850/60';
  return (
    '<li class="flex flex-wrap items-start gap-3 px-3 py-3 lg:flex-nowrap lg:items-center lg:gap-4 lg:px-4 ' +
    outerClass +
    (rejected ? ' opacity-60' : '') +
    '">' +
    scoreGutter +
    bodyHtml +
    actionHtml +
    '</li>'
  );
}

function renderCoverageBadge(release) {
  const coveredSeasons = Array.isArray(release.covered_seasons) ? release.covered_seasons : [];
  const seasonCount = release.known_total_seasons;
  const coverageText = coveredSeasons.length ? `S${coveredSeasons.join(', S')}` : 'Season coverage unknown';
  const countText = seasonCount
    ? `${release.covered_season_count || coveredSeasons.length}/${seasonCount} seasons`
    : `${release.covered_season_count || coveredSeasons.length} seasons`;
  const seriesBadge =
    release.is_complete_series || release.covers_all_known_seasons
      ? '<span class="badge badge-green">Complete series</span>'
      : '';
  const sizePerSeason = release.size_per_season
    ? '<span data-release-size-per-season="true" class="' +
      (release.size_per_season_passed === true
        ? 'text-emerald-400'
        : release.size_per_season_passed === false
          ? 'text-red-400'
          : 'text-gray-400') +
      '">' +
      escapeHtml(release.size_per_season) +
      '/season</span>'
    : '';

  return (
    '<div class="mt-1 flex flex-wrap items-center gap-2 text-xs text-gray-400">' +
    '<span class="badge badge-blue">' +
    escapeHtml(countText) +
    '</span>' +
    '<span>' +
    escapeHtml(coverageText) +
    '</span>' +
    sizePerSeason +
    seriesBadge +
    '</div>'
  );
}

// ── Season pack helpers (shared by the inline per-season drawer and the
// "Season packs" scope tab) ──
const SEASON_PACK_ICON_SVG =
  '<svg class="w-3.5 h-3.5 text-brand-400 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M20 7l-8-4-8 4m16 0l-8 4m8-4v10l-8 4m0-10L4 7m8 4v10M4 7v10l8 4"/></svg>';

function isMultiSeasonRelease(release) {
  const scope = release.target_scope || {};
  const coveredSeasons = Array.isArray(release.covered_seasons) ? release.covered_seasons : [];
  return (
    scope.type === 'multi_season_pack' ||
    scope.type === 'complete_series' ||
    !!release.is_complete_series ||
    coveredSeasons.length > 1
  );
}

// Single source of truth for "this episode needs nothing further". The backend
// enum only has `completed`, but older payloads (and the Plex sync path) can
// still surface `available`, so both are treated as complete.
export function isEpisodeComplete(episode) {
  const status = episode && episode.status;
  return status === 'available' || status === 'completed';
}

function seasonNeededCount(season) {
  return (season && season.episodes ? season.episodes : []).filter(function (ep) {
    return !isEpisodeComplete(ep);
  }).length;
}

function isSeasonPackEligible(season) {
  const episodes = (season && season.episodes) || [];
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  return !episodes.some(function (ep) {
    const airDate = ep.air_date ? new Date(ep.air_date + 'T00:00:00') : null;
    return isEpisodeComplete(ep) || ep.status === 'unreleased' || (airDate && airDate > today);
  });
}

function renderSeasonPackSearchButton(requestId, season) {
  if (!isSeasonPackEligible(season)) {
    return '<span class="text-[11px] text-gray-500">Pack search skipped: season is incomplete or partly available</span>';
  }
  return (
    '<button type="button" onclick="searchSeasonPacks(' +
    requestId +
    ', ' +
    season.season_number +
    '); event.preventDefault(); event.stopPropagation();" class="' +
    SEASON_PACK_SEARCH_BUTTON_CLASS +
    '">Search packs</button>'
  );
}

function findDetailsSeason(requestId, seasonNumber) {
  const data = window.currentDetailsData;
  if (!data || !data.tv_info || !Array.isArray(data.tv_info.seasons)) return null;
  if (data.request && data.request.id !== requestId) return null;
  return (
    data.tv_info.seasons.find(function (s) {
      return s.season_number === seasonNumber;
    }) || null
  );
}

// Coverage line for a single-season pack. The backend parser treats a season
// pack as covering the entire season (episode granularity is not parsed for
// packs), so the bar is full-width; the label compares that coverage to the
// episodes still needed (non-available/completed) in the season.
function renderPackCoverage(release, season) {
  const scope = release.target_scope || {};
  if (scope.type !== 'season_pack') return '';
  const episodes = (season && season.episodes) || [];
  const total = episodes.length;
  if (!total) return '';
  const needed = seasonNeededCount(season);
  const neededText = needed ? 'all ' + needed + ' needed' : 'none still needed';
  return (
    '<div class="mt-1.5 flex flex-wrap items-center gap-1.5">' +
    '<div class="flex h-1.5 w-24 lg:w-40 overflow-hidden rounded-full bg-gray-700/60"><div class="bg-emerald-500" style="width:100%"></div></div>' +
    '<span class="text-[11px] text-emerald-400">' +
    total +
    '/' +
    total +
    ' episodes · ' +
    neededText +
    '</span>' +
    '</div>'
  );
}

// Shared pack row renderer: a bucket-variant release card with an episode
// coverage line (single-season packs) or the season-coverage badge
// (multi-season / complete-series packs).
function renderPackRow(release, requestId, season) {
  const coverageHtml = isMultiSeasonRelease(release)
    ? renderCoverageBadge(release)
    : renderPackCoverage(release, season);
  return renderReleaseCard(release, requestId, { bucket: true, coverageHtml: coverageHtml });
}

const SEASON_PACK_SEARCH_BUTTON_CLASS =
  'shrink-0 rounded-lg bg-brand-600 hover:bg-brand-500 px-2.5 py-1 text-[11px] font-semibold text-white';
const SEASON_PACK_EMPTY_MESSAGE =
  '<div class="text-gray-500 text-sm py-2">No cached season-pack results yet. Search to fetch fresh results from your indexers.</div>';

function renderSeasonPackRows(releases, requestId, season) {
  if (releases.length) return releases.map((r) => renderPackRow(r, requestId, season)).join('');
  return isSeasonPackEligible(season) ? SEASON_PACK_EMPTY_MESSAGE : '';
}

// Active staged torrents whose scope covers a whole season (or the series).
// These are the reason an episode can show "Replace" with no visible staged
// candidate: the staged item is a pack, and its cached release row may have been
// purged from the release cache, so the pack rows alone cannot explain the
// state. Surfacing them keeps the drawer honest about what is actually staged.
function stagedPacksForSeason(stagedTorrents, seasonNumber) {
  return (stagedTorrents || []).filter(function (torrent) {
    if (torrent.status && torrent.status !== 'staged') return false;
    const scope = torrent.target_scope || {};
    if (scope.type === 'complete_series') return true;
    if (scope.type === 'season_pack' || scope.type === 'multi_season_pack') {
      return Array.isArray(scope.season_numbers) && scope.season_numbers.includes(seasonNumber);
    }
    return false;
  });
}

// Staged packs already present in the cached pack rows render there (with their
// score/meta and the inline Staged pill), so only unmatched ones need a
// synthetic row.
function stagedPacksMissingFromRows(stagedPacks, releases) {
  const cachedTitles = new Set(
    (releases || []).map(function (r) {
      return String(r.title || '');
    }),
  );
  return (stagedPacks || []).filter(function (staged) {
    return !cachedTitles.has(String(staged.title || ''));
  });
}

// Short type-only label for prose ("covered by a staged season pack").
function stagedScopeTypeLabel(staged) {
  const type = (staged.target_scope || {}).type;
  if (type === 'complete_series') return 'complete series';
  if (type === 'multi_season_pack') return 'multi-season pack';
  if (type === 'season_pack') return 'season pack';
  return 'selection';
}

function stagedScopeLabel(staged) {
  const scope = staged.target_scope || {};
  if (scope.type === 'complete_series') return 'Complete series';
  const seasons = Array.isArray(scope.season_numbers) ? scope.season_numbers : [];
  if (scope.type === 'multi_season_pack') return 'Multi-season pack · S' + seasons.join(', S');
  if (scope.type === 'season_pack') return 'Season pack' + (seasons.length ? ' · S' + seasons.join(', S') : '');
  return 'Staged selection';
}

// Synthetic row for a staged pack with no cached release row. Mirrors the
// recessed dark staged card, minus the score/meta the cache would have carried.
function renderStagedPackRow(staged) {
  const actions = staged.id
    ? '<div class="ml-auto flex items-center gap-1.5 shrink-0">' +
      renderIconAction('stage', 'Already staged for review', '', true) +
      renderIconAction(
        'approve',
        'Approve and download now',
        ' onclick="inlineStagedAction(\'/staged/' +
          staged.id +
          '/approve\', this); event.preventDefault(); event.stopPropagation();"',
      ) +
      renderIconAction(
        'reject',
        'Reject staged release',
        ' onclick="inlineStagedAction(\'/staged/' +
          staged.id +
          '/discard\', this); event.preventDefault(); event.stopPropagation();"',
      ) +
      '</div>'
    : '';
  return (
    '<div class="rounded-xl bg-surface-950 px-3 py-2 flex flex-wrap items-start gap-3 lg:flex-nowrap lg:items-center lg:gap-3.5" data-staged-pack-row="true">' +
    '<div class="min-w-0 flex-1 basis-[70%] lg:basis-auto">' +
    '<div class="flex items-center gap-2 flex-wrap">' +
    '<span class="min-w-0 text-[13px] leading-snug text-white font-medium overflow-wrap-anywhere lg:truncate">' +
    escapeHtml(staged.title || 'Staged pack') +
    '</span>' +
    '<span class="inline-flex items-center rounded-full px-2 py-0.5 text-[10px] font-medium bg-cyan-900/60 text-cyan-300 ring-1 ring-inset ring-cyan-700/40">Staged</span>' +
    '</div>' +
    '<div class="text-[11px] leading-tight text-gray-400 flex items-center gap-1 lg:gap-1.5 flex-wrap">' +
    '<span>' +
    escapeHtml(stagedScopeLabel(staged)) +
    '</span>' +
    '<span class="text-gray-600">·</span>' +
    '<span class="text-gray-500">no cached result — awaiting approval</span>' +
    '</div>' +
    '</div>' +
    actions +
    '</div>'
  );
}

function renderStagedPackRows(stagedPacks) {
  return (stagedPacks || [])
    .map(function (staged) {
      return renderStagedPackRow(staged);
    })
    .join('');
}

// Inline "Season packs" sub-drawer rendered as the first row inside each
// season's accordion in the "All results" scope. Brand-tinted so it stands
// apart from episode rows; the id keeps open/closed state across re-renders
// via captureDetailsAccordionState/restoreDetailsAccordionState.
function renderSeasonPacksDrawer(requestId, season, seasonPacks, stagedPacks) {
  const seasonNumber = season.season_number;
  const orphanStaged = stagedPacksMissingFromRows(stagedPacks, seasonPacks);
  const countParts = [];
  if (orphanStaged.length) countParts.push(orphanStaged.length + ' staged');
  countParts.push(seasonPacks.length + ' cached');
  // A staged pack the user cannot see is the whole problem, so open the drawer.
  const openAttr = orphanStaged.length ? ' open' : '';
  return (
    '<details id="season-packs-details-' +
    requestId +
    '-' +
    seasonNumber +
    '" class="group rounded-xl border border-gray-700/60 bg-surface-900/60" ontoggle="window.updateTvAccordionControls && window.updateTvAccordionControls()"' +
    openAttr +
    '>' +
    '<summary class="flex flex-wrap items-center gap-3.5 lg:flex-nowrap cursor-pointer px-4 py-3.5 hover:bg-surface-850/60 transition-colors">' +
    '<svg class="accordion-chevron w-3.5 h-3.5 text-gray-500 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7"/></svg>' +
    SEASON_PACK_ICON_SVG +
    '<span class="text-sm text-white font-medium">Season packs</span>' +
    '<span class="text-xs ' +
    (orphanStaged.length ? 'text-cyan-300' : 'text-gray-500') +
    '">' +
    escapeHtml(countParts.join(' · ')) +
    '</span>' +
    '<div class="ml-auto flex min-w-0 items-center gap-2">' +
    renderSeasonPackSearchButton(requestId, season) +
    '</div>' +
    '</summary>' +
    '<div class="px-2">' +
    renderSearchStateLine('season:' + requestId + ':' + seasonNumber) +
    '</div>' +
    '<div class="px-1 pb-2 pt-0.5 space-y-1.5 lg:px-3 lg:pb-3" data-season-pack-results="' +
    requestId +
    '-' +
    seasonNumber +
    '">' +
    renderStagedPackRows(orphanStaged) +
    // With a staged pack shown, the "nothing cached" prompt would be
    // actively confusing, so it is suppressed.
    (seasonPacks.length || (!orphanStaged.length && !searchFailed('season:' + requestId + ':' + seasonNumber))
      ? renderSeasonPackRows(seasonPacks, requestId, season)
      : '') +
    '</div>' +
    '</details>'
  );
}

// Per-season group card for the "Season packs" scope tab: header row with
// pack count + needed-episode summary + a per-season "Search packs" button,
// followed by the shared pack rows.
function renderSeasonPackGroup(requestId, season, seasonPacks, stagedPacks) {
  const seasonNumber = season.season_number;
  const total = (season.episodes || []).length;
  const needed = seasonNeededCount(season);
  const orphanStaged = stagedPacksMissingFromRows(stagedPacks, seasonPacks);
  const packCountText = seasonPacks.length
    ? seasonPacks.length + ' pack' + (seasonPacks.length === 1 ? '' : 's')
    : 'no cached packs';
  const stagedText = orphanStaged.length ? orphanStaged.length + ' staged · ' : '';
  const headerMeta = stagedText + packCountText + ' · need ' + needed + ' of ' + total + ' episodes';
  return (
    '<div class="rounded-xl border border-gray-700/60 bg-surface-850 overflow-hidden">' +
    '<div class="flex flex-wrap items-center gap-3 px-3 py-3 lg:flex-nowrap lg:px-4 border-b border-gray-700/40 bg-surface-900/40">' +
    '<span class="text-white font-medium text-sm">Season ' +
    seasonNumber +
    '</span>' +
    '<span class="text-xs text-gray-500">' +
    escapeHtml(headerMeta) +
    '</span>' +
    '<div class="ml-auto flex items-center gap-2">' +
    renderSeasonPackSearchButton(requestId, season) +
    '</div>' +
    '</div>' +
    '<div class="px-2.5">' +
    renderSearchStateLine('season:' + requestId + ':' + seasonNumber) +
    '</div>' +
    '<div class="p-1.5 space-y-1.5 lg:p-2.5" data-season-pack-results="' +
    requestId +
    '-' +
    seasonNumber +
    '">' +
    renderStagedPackRows(orphanStaged) +
    (seasonPacks.length || (!orphanStaged.length && !searchFailed('season:' + requestId + ':' + seasonNumber))
      ? renderSeasonPackRows(seasonPacks, requestId, season)
      : '') +
    '</div>' +
    '</div>'
  );
}

// Active staged torrents whose scope spans more than one season (multi-season
// packs and complete-series packs). These are what the "Multi-season packs"
// group has to let the user manage, not just per-season packs.
function stagedMultiSeasonPacks(stagedTorrents) {
  return (stagedTorrents || []).filter(function (torrent) {
    if (torrent.status && torrent.status !== 'staged') return false;
    const scope = torrent.target_scope || {};
    if (scope.type === 'complete_series' || scope.type === 'multi_season_pack') return true;
    return scope.type === 'season_pack' && Array.isArray(scope.season_numbers) && scope.season_numbers.length > 1;
  });
}

// "Multi-season packs" group at the bottom of the "Season packs" scope tab.
// Carries its own search action plus any staged multi-season pack so the pack
// can be approved or discarded without hunting through the season groups.
function renderMultiSeasonPackGroup(requestId, multiSeasonReleases, stagedPacks) {
  const orphanStaged = stagedPacksMissingFromRows(stagedPacks, multiSeasonReleases);
  const countParts = [];
  if (orphanStaged.length) countParts.push(orphanStaged.length + ' staged');
  countParts.push(
    multiSeasonReleases.length
      ? multiSeasonReleases.length +
          ' pack' +
          (multiSeasonReleases.length === 1 ? '' : 's') +
          ' spanning multiple seasons'
      : 'no cached multi-season packs',
  );
  const rows = multiSeasonReleases.length
    ? multiSeasonReleases
        .map(function (r) {
          return renderPackRow(r, requestId, null);
        })
        .join('')
    : orphanStaged.length || searchFailed('multi:' + requestId)
      ? ''
      : '<div class="text-gray-500 text-sm py-2">No cached multi-season pack results yet. Search to fetch fresh results from your indexers.</div>';
  return (
    '<div class="rounded-xl border border-gray-700/60 bg-surface-850 overflow-hidden">' +
    '<div class="flex flex-wrap items-center gap-3 px-3 py-3 lg:flex-nowrap lg:px-4 border-b border-gray-700/40 bg-surface-900/40">' +
    '<span class="text-white font-medium text-sm">Multi-season packs</span>' +
    '<span class="text-xs ' +
    (orphanStaged.length ? 'text-cyan-300' : 'text-gray-500') +
    '">' +
    escapeHtml(countParts.join(' · ')) +
    '</span>' +
    '<div class="ml-auto flex items-center gap-2">' +
    '<button type="button" onclick="searchMultiSeasonPacks(' +
    requestId +
    ')" class="' +
    SEASON_PACK_SEARCH_BUTTON_CLASS +
    '">Search multi-season</button>' +
    '</div>' +
    '</div>' +
    '<div class="px-2.5">' +
    renderSearchStateLine('multi:' + requestId) +
    '</div>' +
    '<div class="p-1.5 space-y-2 lg:p-2.5" data-multi-season-pack-results="' +
    requestId +
    '">' +
    renderStagedPackRows(orphanStaged) +
    rows +
    '</div>' +
    '</div>'
  );
}

function stagedTorrentForEpisode(stagedTorrents, seasonNumber, episodeNumber) {
  return (
    (stagedTorrents || []).find(function (torrent) {
      const scope = torrent.target_scope || {};
      if (scope.type === 'single_episode') {
        return scope.season_number === seasonNumber && scope.episode_number === episodeNumber;
      }
      if (scope.type === 'season_pack' || scope.type === 'multi_season_pack') {
        return Array.isArray(scope.season_numbers) && scope.season_numbers.includes(seasonNumber);
      }
      return scope.type === 'complete_series';
    }) || null
  );
}

const TV_ACCORDION_TOGGLE_CLASS =
  'tv-accordion-toggle inline-flex items-center justify-center rounded-md border border-gray-600/80 bg-surface-900/70 px-2.5 py-1 text-xs font-medium leading-4 text-gray-200 shadow-sm transition-colors hover:border-brand-400/70 hover:bg-surface-800 hover:text-white focus:outline-none focus:ring-2 focus:ring-brand-400/60 focus:ring-offset-2 focus:ring-offset-surface-900';

function renderTvAccordionToggle(scope, requestId, seasonNumber = null) {
  const toggleAttr = scope === 'season' ? 'data-tv-accordion-toggle="season"' : 'data-tv-accordion-toggle="panel"';
  const seasonAttrs = scope === 'season' ? ' data-season-number="' + seasonNumber + '"' : '';
  const clickHandler =
    scope === 'season'
      ? 'event.preventDefault(); event.stopPropagation(); toggleTvSeasonDetails(' +
        requestId +
        ', ' +
        seasonNumber +
        ');'
      : 'toggleTvDetailsAll(' + requestId + ');';

  return (
    '<button type="button" ' +
    toggleAttr +
    ' data-request-id="' +
    requestId +
    '"' +
    seasonAttrs +
    ' aria-expanded="false" onclick="' +
    clickHandler +
    '" class="' +
    TV_ACCORDION_TOGGLE_CLASS +
    '">Expand all</button>'
  );
}

function episodeStatusBadge(status) {
  const colors = {
    received: 'badge-gray',
    searching: 'badge-blue',
    pending: 'badge-yellow',
    unreleased: 'badge-purple',
    staged: 'badge-cyan',
    downloading: 'badge-blue',
    completed: 'badge-green',
    available: 'badge-green',
    partially_available: 'badge-yellow',
    failed: 'badge-blue',
  };
  return colors[status] || 'badge-gray';
}

const EPISODE_STATUS = {
  downloading: ['Downloading', 'badge-blue'],
  staged: ['Staged', 'badge-cyan'],
  searching: ['Searching', 'badge-blue'],
  queued: ['Queued', 'badge-purple'],
  pending: ['Pending', 'badge-yellow'],
  failed: ['Failed', 'badge-red'],
  denied: ['Denied', 'badge-red'],
  unreleased: ['Unreleased', 'badge-gray'],
  available: ['Available', 'badge-green'],
};

function episodeSearchKey(requestId, seasonNumber, episodeNumber) {
  return 'episode:' + requestId + ':' + seasonNumber + ':' + episodeNumber;
}

// One status per episode: a live search wins over the stored status, except for
// episodes that are already available.
export function episodeDisplayStatus(episode, searchState = null) {
  if (isEpisodeComplete(episode)) return 'available';
  if (searchState?.state === 'running') return 'searching';
  if (searchState?.state === 'queued') return 'queued';
  const status = episode.status;
  if (['staged', 'downloading', 'unreleased', 'denied', 'failed', 'searching'].includes(status)) return status;
  if (searchState?.state === 'failed') return 'failed';
  if (episode.last_search?.status === 'running') return 'searching';
  if (episode.last_search?.status === 'failed') return 'failed';
  return 'pending';
}

function parseUtc(value) {
  const text = String(value || '');
  return new Date(/(z|[+-]\d\d:?\d\d)$/i.test(text) ? text : text + 'Z');
}

function shortAge(value) {
  const then = parseUtc(value).getTime();
  if (!value || Number.isNaN(then)) return '';
  const minutes = Math.max(Math.floor((Date.now() - then) / 60000), 0);
  if (minutes < 1) return 'just now';
  if (minutes < 60) return minutes + ' min ago';
  if (minutes < 1440) return Math.floor(minutes / 60) + ' h ago';
  return Math.floor(minutes / 1440) + ' d ago';
}

export function formatLastSearchNote(lastSearch) {
  if (!lastSearch) return '';
  const age = shortAge(lastSearch.searched_at);
  const when = age ? ' ' + age : '';
  if (lastSearch.status === 'running') return 'Search started' + when;
  if (lastSearch.status === 'failed') return 'Search failed' + when;
  const count = Number(lastSearch.results_count || 0);
  if (!count) return 'Searched' + when + ', no results';
  const nonePassed = lastSearch.passed_count === 0 ? ', none passed' : '';
  return 'Searched' + when + ', ' + count + ' result' + (count === 1 ? '' : 's') + nonePassed;
}

function seasonCountsText(requestId, season, { separator = ', ', omit = [] } = {}) {
  const counts = {};
  (season.episodes || []).forEach(function (ep) {
    const key = episodeDisplayStatus(
      ep,
      getSearchState(episodeSearchKey(requestId, season.season_number, ep.episode_number)),
    );
    counts[key] = (counts[key] || 0) + 1;
  });
  return Object.keys(EPISODE_STATUS)
    .filter((key) => counts[key] && !omit.includes(key))
    .map((key) => counts[key] + ' ' + EPISODE_STATUS[key][0].toLowerCase())
    .join(separator);
}

// Header summary: the episodes that still need something, across all seasons.
export function showCountsText(data) {
  return (data.tv_info?.seasons || []).length
    ? seasonCountsText(
        data.request.id,
        { episodes: data.tv_info.seasons.flatMap((season) => season.episodes || []) },
        { separator: ' · ', omit: ['available', 'unreleased'] },
      )
    : '';
}

// Empty-result placeholders are hidden under a failed search.
function searchFailed(key) {
  return getSearchState(key)?.state === 'failed';
}

function renderSearchStateContent(key) {
  const search = getSearchState(key);
  if (!search) return '';
  if (search.state === 'running') return renderSearchLoadingState('Searching...');
  if (search.state === 'queued') {
    return '<div class="py-2 text-sm text-purple-300" role="status">Queued. Starts after the current search.</div>';
  }
  if (search.state === 'partial') {
    return (
      '<div class="py-2 text-sm text-amber-300" role="alert">Search incomplete: ' +
      escapeHtml(search.message) +
      '</div>'
    );
  }
  return '<div class="py-2 text-sm text-red-400" role="alert">Search failed: ' + escapeHtml(search.message) + '</div>';
}

function renderSearchStateLine(key) {
  return '<div data-search-state="' + escapeHtml(key) + '">' + renderSearchStateContent(key) + '</div>';
}

// Repaint search indicators in place, without re-rendering the accordion.
export function syncSearchIndicators() {
  const root = document.getElementById('request-details-releases');
  const data = window.currentDetailsData;
  if (root) {
    root.querySelectorAll('[data-search-state]').forEach(function (line) {
      line.innerHTML = renderSearchStateContent(line.dataset.searchState);
    });
  }
  if (root && data?.tv_info) {
    const requestId = data.request.id;
    (data.tv_info.seasons || []).forEach(function (season) {
      (season.episodes || []).forEach(function (ep) {
        const id = requestId + '-' + season.season_number + '-' + ep.episode_number;
        const badge = root.querySelector('[data-episode-status="' + id + '"]');
        if (!badge) return;
        const search = getSearchState(episodeSearchKey(requestId, season.season_number, ep.episode_number));
        const key = episodeDisplayStatus(ep, search);
        badge.className = 'badge ' + EPISODE_STATUS[key][1];
        badge.textContent =
          EPISODE_STATUS[key][0] + (badge.dataset.suffix && key === 'staged' ? badge.dataset.suffix : '');
      });
      const counts = root.querySelector('[data-season-counts="' + requestId + '-' + season.season_number + '"]');
      if (counts) counts.textContent = seasonCountsText(requestId, season);
    });
  }
  window.syncSearchButtons?.();
}

// ── Staged tab ──
const stagedSelections = new Map(); // requestId -> Set of selected torrent ids
const busyStagedIds = new Set();
const busyBulkRequests = new Set();

function stagedSelection(requestId) {
  if (!stagedSelections.has(requestId)) stagedSelections.set(requestId, new Set());
  return stagedSelections.get(requestId);
}

function scopeSortKey(torrent) {
  const scope = torrent.target_scope || {};
  const season = scope.season_number ?? scope.season_numbers?.[0] ?? Number.MAX_SAFE_INTEGER;
  return [Number(season), Number(scope.episode_number ?? 0)];
}

function compareStaged(a, b) {
  const left = scopeSortKey(a);
  const right = scopeSortKey(b);
  return left[0] - right[0] || left[1] - right[1];
}

function coverageLabel(torrent) {
  const scope = torrent.target_scope || {};
  const pad = (value) => String(value).padStart(2, '0');
  if (scope.type === 'single_episode') return 'S' + pad(scope.season_number) + 'E' + pad(scope.episode_number);
  if (scope.type === 'complete_series') return 'Complete series';
  const seasons = scope.season_numbers || (scope.season_number != null ? [scope.season_number] : []);
  if (!seasons.length) return 'Unknown coverage';
  return (seasons.length > 1 ? 'Seasons ' : 'Season ') + seasons.join(', ') + ' pack';
}

function formatBytes(bytes) {
  const value = Number(bytes);
  if (bytes == null || !Number.isFinite(value)) return '';
  if (value >= 1024 ** 3) return (value / 1024 ** 3).toFixed(1) + ' GB';
  return Math.round(value / 1024 ** 2) + ' MB';
}

function renderStagedItem(torrent, requestId, readOnly) {
  const id = Number(torrent.id);
  const meta = [
    formatBytes(torrent.size),
    torrent.score != null ? 'Score ' + torrent.score : '',
    torrent.seeders != null ? torrent.seeders + ' seeders' : '',
    torrent.indexer || '',
    torrent.created_at ? 'Staged ' + shortAge(torrent.created_at) : '',
  ]
    .filter(Boolean)
    .map(escapeHtml)
    .join(' · ');
  const busy = busyStagedIds.has(id) || busyBulkRequests.has(requestId) ? ' disabled' : '';
  const actionClass =
    'tap inline-flex min-h-8 items-center gap-1.5 rounded-lg border px-3 text-xs font-semibold disabled:opacity-50 ';
  const action = (kind, label, path) =>
    '<button type="button" class="' +
    actionClass +
    RELEASE_ACTION_CLASSES[kind] +
    '" onclick="inlineStagedAction(\'/staged/' +
    id +
    '/' +
    path +
    '\', this)"' +
    busy +
    '>' +
    RELEASE_ACTION_ICONS[kind] +
    label +
    '</button>';
  const checkbox = readOnly
    ? ''
    : '<label class="details-check shrink-0"><input type="checkbox" class="details-staged-checkbox h-5 w-5" value="' +
      id +
      '" aria-label="Select ' +
      escapeHtml(coverageLabel(torrent) + ' ' + (torrent.title || '')) +
      '" onchange="toggleDetailsStagedSelection(' +
      requestId +
      ', this)"' +
      (stagedSelection(requestId).has(id) ? ' checked' : '') +
      '></label>';
  return (
    '<li class="flex items-start gap-1.5 rounded-xl bg-surface-950 p-2.5" data-staged-item="' +
    id +
    '">' +
    checkbox +
    '<div class="min-w-0 flex-1 space-y-1">' +
    '<div class="text-xs font-mono font-semibold text-cyan-300">' +
    escapeHtml(coverageLabel(torrent)) +
    '</div>' +
    '<div class="text-[13px] leading-snug text-white overflow-wrap-anywhere">' +
    escapeHtml(torrent.title || 'Unknown release') +
    '</div>' +
    '<div class="text-[11px] text-gray-400 overflow-wrap-anywhere">' +
    meta +
    '</div>' +
    (readOnly
      ? ''
      : '<div class="flex flex-wrap gap-2 pt-1">' +
        action('approve', 'Approve', 'approve') +
        action('reject', 'Reject', 'discard') +
        '</div>') +
    '</div>' +
    '</li>'
  );
}

function renderStagedPanel(requestId, staged, approved) {
  const selection = stagedSelection(requestId);
  const ids = new Set(staged.map((torrent) => Number(torrent.id)));
  selection.forEach((id) => {
    if (!ids.has(id)) selection.delete(id);
  });
  const busy = busyBulkRequests.has(requestId);
  const disabled = busy || !selection.size ? ' disabled' : '';
  const bulkButton = (action, label, tone) =>
    '<button type="button" class="' +
    tone +
    ' btn-sm" data-details-bulk="' +
    action +
    '" onclick="bulkDetailsStagedAction(' +
    requestId +
    ", '" +
    action +
    '\')"' +
    disabled +
    '>' +
    label +
    '</button>';
  const list = staged.length
    ? '<ul class="space-y-2">' +
      staged.map((torrent) => renderStagedItem(torrent, requestId, false)).join('') +
      '</ul>' +
      '<div class="details-bulk-bar flex flex-wrap items-center gap-x-2 gap-y-1 border-t border-gray-700/60 bg-surface-900 py-2">' +
      '<label class="details-check gap-2 text-xs text-gray-300"><input type="checkbox" class="h-5 w-5" data-details-select-all onchange="toggleDetailsStagedAll(' +
      requestId +
      ', this)"' +
      (selection.size === staged.length ? ' checked' : '') +
      '>All</label>' +
      '<span class="text-xs text-gray-400" data-details-selected-count aria-live="polite">' +
      selection.size +
      ' selected</span>' +
      '<div class="ml-auto flex gap-2 sm:ml-2">' +
      bulkButton('approve', 'Approve<span class="sr-only sm:not-sr-only"> selected</span>', 'btn-success') +
      bulkButton('discard', 'Reject<span class="sr-only sm:not-sr-only"> selected</span>', 'btn-danger') +
      '</div></div>'
    : '<div class="text-gray-500 text-sm py-2">Nothing is staged. Stage a release from Episodes or Season packs to review it here.</div>';
  const downloading = approved.length
    ? '<h3 class="form-label pt-2">Downloading</h3><ul class="space-y-2" data-staged-downloading>' +
      approved.map((torrent) => renderStagedItem(torrent, requestId, true)).join('') +
      '</ul>'
    : '';
  return downloading ? list + downloading : list;
}

function syncStagedControls(requestId) {
  const panel = document.getElementById('scope-staged-' + requestId);
  if (!panel) return;
  const selection = stagedSelection(requestId);
  const boxes = Array.from(panel.querySelectorAll('.details-staged-checkbox'));
  const busy = busyBulkRequests.has(requestId);
  boxes.forEach((box) => {
    box.checked = selection.has(Number(box.value));
  });
  const all = panel.querySelector('[data-details-select-all]');
  if (all) {
    all.checked = boxes.length > 0 && selection.size === boxes.length;
    all.indeterminate = selection.size > 0 && selection.size < boxes.length;
  }
  const count = panel.querySelector('[data-details-selected-count]');
  if (count) count.textContent = selection.size + ' selected';
  panel.querySelectorAll('[data-details-bulk]').forEach((button) => {
    button.disabled = busy || !selection.size;
  });
  panel.querySelectorAll('[data-staged-item] button').forEach((button) => {
    button.disabled = busy || busyStagedIds.has(Number(button.closest('[data-staged-item]').dataset.stagedItem));
  });
}

export function toggleDetailsStagedSelection(requestId, checkbox) {
  const selection = stagedSelection(requestId);
  if (checkbox.checked) selection.add(Number(checkbox.value));
  else selection.delete(Number(checkbox.value));
  syncStagedControls(requestId);
}

export function toggleDetailsStagedAll(requestId, toggle) {
  const selection = stagedSelection(requestId);
  selection.clear();
  if (toggle.checked) {
    document
      .querySelectorAll('#scope-staged-' + requestId + ' .details-staged-checkbox')
      .forEach((box) => selection.add(Number(box.value)));
  }
  syncStagedControls(requestId);
}

// Release names are too long for dialogs and toasts; name what they cover.
function stagedItemName(id, fallback) {
  const torrent = (window.currentDetailsData?.active_staged_torrents || []).find((t) => Number(t.id) === Number(id));
  const label = torrent ? coverageLabel(torrent) : '';
  return label && label !== 'Unknown coverage' ? label : fallback || '#' + id;
}

export async function bulkDetailsStagedAction(requestId, action) {
  if (busyBulkRequests.has(requestId)) return;
  const selection = stagedSelection(requestId);
  const ids = Array.from(selection).filter((id) => !busyStagedIds.has(id));
  if (!ids.length) {
    window.showToast('Select one or more staged releases first.');
    return;
  }
  busyBulkRequests.add(requestId);
  syncStagedControls(requestId);
  try {
    const formData = new FormData();
    formData.append('action', action);
    ids.forEach((id) => formData.append('torrent_ids', String(id)));
    const { response, cancelled } = await postWithConfirm('/staged/bulk', formData, (warnings) => {
      const byCode = new Map();
      warnings.forEach((warning) => {
        if (!byCode.has(warning.code)) byCode.set(warning.code, []);
        byCode.get(warning.code).push(`${stagedItemName(warning.torrent_id, warning.title)}: ${warning.message}`);
      });
      return Array.from(byCode, ([code, messages]) => ({
        message: `${messages.join('\n')}\n\nApprove these anyway?`,
        confirmLabel: 'Approve anyway',
        code,
      }));
    });
    if (cancelled) return;
    if (!response.ok) {
      const errorData = await response.json().catch(() => null);
      throw new Error(errorData?.detail || errorData?.message || `Server error: ${response.status}`);
    }
    const data = await response.json().catch(() => ({}));
    const failed = data.failed || [];
    const failedIds = new Set(failed.map((item) => Number(item.id)));
    ids.forEach((id) => {
      if (!failedIds.has(id)) selection.delete(id);
    });
    const verb = action === 'approve' ? 'Approved' : 'Rejected';
    window.showToast(
      failed.length
        ? `${verb} ${data.processed ?? 0}. Failed ${failed.length}: ` +
            failed
              .map((item) => stagedItemName(item.id, item.title) + (item.error ? ` (${item.error})` : ''))
              .join(', ')
        : data.message || `${verb} ${data.processed ?? ids.length} staged releases`,
    );
    await refreshAfterStagedAction(requestId, data);
  } catch (err) {
    window.showToast('Error: ' + err.message);
  } finally {
    busyBulkRequests.delete(requestId);
    syncStagedControls(requestId);
  }
}

// Refresh the page behind the modal, then the modal if it still shows this show.
async function refreshAfterStagedAction(requestId, data) {
  const pageRefresh = async () => {
    await window.refreshStagedTabData?.();
    if ((data.refresh || []).includes('downloading')) await window.refreshDownloadingTabData?.();
  };
  await Promise.all([pageRefresh(), window.reloadOpenDetailsIfActive?.(requestId)]);
}

// ── Modal tabs ──
// [value, label, short label for phones so all four tabs fit one row]
const DETAILS_TABS = [
  ['all', 'Episodes'],
  ['season_packs', 'Season packs', 'Packs'],
  ['complete_series', 'Complete series', 'Series'],
  ['staged', 'Staged'],
];

function detailsPanelId(requestId, value) {
  return 'scope-' + value.replaceAll('_', '-') + '-' + requestId;
}

function renderPanelAttrs(requestId, value, activeScope) {
  return (
    ' id="' +
    detailsPanelId(requestId, value) +
    '" role="tabpanel" aria-labelledby="details-tab-' +
    value +
    '-' +
    requestId +
    '"' +
    (activeScope === value ? '' : ' hidden')
  );
}

function renderTabBar(requestId, counts, activeScope) {
  return (
    '<div class="details-tabbar" role="tablist" aria-label="Show results">' +
    DETAILS_TABS.map(function ([value, label, shortLabel]) {
      const active = activeScope === value;
      return (
        '<button type="button" role="tab" class="details-tab" id="details-tab-' +
        value +
        '-' +
        requestId +
        '" data-details-tab="' +
        value +
        '" aria-selected="' +
        active +
        '" aria-controls="' +
        detailsPanelId(requestId, value) +
        '" tabindex="' +
        (active ? 0 : -1) +
        '" onclick="setDetailsScope(' +
        requestId +
        ", '" +
        value +
        '\')" onkeydown="handleDetailsTabKey(event, ' +
        requestId +
        ')">' +
        (shortLabel
          ? '<span class="sm:hidden">' + shortLabel + '</span><span class="hidden sm:inline">' + label + '</span>'
          : label) +
        ' <span class="details-tab-count">' +
        counts[value] +
        '</span></button>'
      );
    }).join('') +
    '</div>'
  );
}

export function showDetailsTab(requestId, scope) {
  DETAILS_TABS.forEach(function ([value]) {
    const active = value === scope;
    const tab = document.getElementById('details-tab-' + value + '-' + requestId);
    const panel = document.getElementById(detailsPanelId(requestId, value));
    if (tab) {
      tab.setAttribute('aria-selected', String(active));
      tab.tabIndex = active ? 0 : -1;
      if (active) tab.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
    }
    if (panel) panel.hidden = !active;
  });
}

export function handleDetailsTabKey(event, requestId) {
  const values = DETAILS_TABS.map(([value]) => value);
  const index = values.indexOf(event.currentTarget.dataset.detailsTab);
  const next = {
    ArrowLeft: (index - 1 + values.length) % values.length,
    ArrowRight: (index + 1) % values.length,
    Home: 0,
    End: values.length - 1,
  }[event.key];
  if (next === undefined) return;
  // The document handler uses the arrow keys to change title.
  event.preventDefault();
  event.stopPropagation();
  window.setDetailsScope(requestId, values[next]);
  document.getElementById('details-tab-' + values[next] + '-' + requestId)?.focus();
}

export function renderSeasonAccordion(data) {
  const tvInfo = data.tv_info;
  const requestId = data.request.id;
  const syncState = tvInfo.sync_state || {};

  if (!tvInfo.seasons || tvInfo.seasons.length === 0) {
    const emptyState = syncState.refresh_in_progress
      ? 'No cached season information yet. Background refresh in progress...'
      : 'No season information available.';
    return '<div class="text-gray-500 text-sm">' + escapeHtml(emptyState) + '</div>';
  }

  // Client-only scope (detailsControlState.scope). Defaults to 'all' when the
  // control state has not been initialized yet.
  const controls = (window.detailsControlState && window.detailsControlState[requestId]) || {};
  const scope = controls.scope || 'all';

  // Collect multi-season pack + complete-series releases (now behind scope
  // chips, not their own nested <details> drawers). Reuses the same
  // releases_by_season scan + dedup as the previous deep accordion.
  const seenMultiSeasonReleases = new Set();
  const multiSeasonReleases = [];
  const completeSeriesReleases = [];
  Object.values(tvInfo.releases_by_season || {}).forEach(function (releases) {
    (releases || []).forEach(function (release) {
      const relScope = release.target_scope || {};
      const isCompleteSeries =
        release.is_complete_series || release.covers_all_known_seasons || relScope.type === 'complete_series';
      const releaseKey = release.stored_release_id || release.id || release.title;
      if (isMultiSeasonRelease(release) && !seenMultiSeasonReleases.has(releaseKey)) {
        seenMultiSeasonReleases.add(releaseKey);
        multiSeasonReleases.push(release);
        if (isCompleteSeries) completeSeriesReleases.push(release);
      }
    });
  });

  // Single-season packs grouped under their actual season. releases_by_season
  // buckets multi-season packs under every covered season, so filter those out
  // here — they live in the dedicated "Multi-season packs" group instead.
  const packsBySeason = {};
  let singleSeasonPackCount = 0;
  tvInfo.seasons.forEach(function (season) {
    const seasonReleases = (tvInfo.releases_by_season && tvInfo.releases_by_season[String(season.season_number)]) || [];
    const packs = seasonReleases.filter(function (release) {
      return !isMultiSeasonRelease(release);
    });
    packsBySeason[season.season_number] = packs;
    singleSeasonPackCount += packs.length;
  });
  const totalPackCount = singleSeasonPackCount + multiSeasonReleases.length;

  // Staged packs that span seasons are managed in the multi-season group and
  // (when they cover everything) in the complete-series tab.
  const stagedMultiSeason = stagedMultiSeasonPacks(data.active_staged_torrents);
  const stagedCompleteSeries = stagedMultiSeason.filter(function (staged) {
    return (staged.target_scope || {}).type === 'complete_series';
  });

  // Aggregate availability text from tv_info.aggregate_counts (e.g. "3 of 10 available").
  const aggregateCounts = tvInfo.aggregate_counts || {};
  const aggregateAvailable = Number(aggregateCounts.available || 0);
  const aggregateTotal = Number(aggregateCounts.total || 0);
  const aggregateText = aggregateAvailable + ' of ' + aggregateTotal + ' available';

  const totalEpisodeCount = tvInfo.seasons.reduce(function (sum, season) {
    return sum + (season.episodes || []).length;
  }, 0);

  const activeTorrents = data.active_staged_torrents || [];
  const stagedItems = activeTorrents.filter((torrent) => torrent.status === 'staged').sort(compareStaged);
  const approvedItems = activeTorrents.filter((torrent) => torrent.status === 'approved').sort(compareStaged);

  const tabBar = renderTabBar(
    requestId,
    {
      all: totalEpisodeCount,
      season_packs: totalPackCount,
      complete_series: completeSeriesReleases.length,
      staged: stagedItems.length,
    },
    scope,
  );

  // ── Section: All results (2-level Season → Episode accordion) ──
  const panelToggle =
    '<div class="flex items-center justify-between gap-2"><span class="text-xs text-gray-500">' +
    escapeHtml(aggregateText) +
    '</span>' +
    renderTvAccordionToggle('panel', requestId) +
    '</div>';

  const seasonAccordion = tvInfo.seasons
    .map(function (season) {
      const seasonKey = String(season.season_number);
      const seasonBadgeClass = episodeStatusBadge(season.status);
      const seasonPacks = packsBySeason[season.season_number] || [];
      const packsChip = seasonPacks.length
        ? '<span class="inline-flex items-center gap-1 rounded-full border border-brand-500/30 bg-brand-600/10 px-2 py-0.5 text-[11px] text-brand-300">' +
          seasonPacks.length +
          ' pack' +
          (seasonPacks.length === 1 ? '' : 's') +
          '</span>'
        : '';
      const hasMarkable = (season.episodes || []).some(function (ep) {
        return !isEpisodeComplete(ep);
      });
      const seasonHasStaged = (season.episodes || []).some(function (ep) {
        return ep.status === 'staged';
      });
      const seasonStagedPacks = stagedPacksForSeason(data.active_staged_torrents, season.season_number);

      // Secondary season actions sit on their own quiet second line (indented
      // to clear the chevron) so the headline row only carries the season
      // name, progress summary, pack chip, and status badge.
      const seasonLinks =
        '<div class="flex flex-wrap items-center gap-5 pl-7 text-xs">' +
        (hasMarkable
          ? '<button type="button" onclick="markSeasonAvailable(' +
            requestId +
            ', ' +
            season.id +
            '); event.stopPropagation();" class="text-brand-400 hover:text-brand-300">Mark all</button>'
          : '') +
        '<button type="button" onclick="stageIndividualEpisodes(this, ' +
        requestId +
        ', ' +
        season.season_number +
        '); event.preventDefault(); event.stopPropagation();" class="text-brand-400 hover:text-brand-300">Stage individual episodes</button>' +
        '</div>';

      const episodeHtml = (season.episodes || [])
        .map(function (ep) {
          const epKey = seasonKey + '-' + ep.episode_number;
          const searchKey = episodeSearchKey(requestId, season.season_number, ep.episode_number);
          const searchState = getSearchState(searchKey);
          const statusKey = episodeDisplayStatus(ep, searchState);
          const searchNote = formatLastSearchNote(ep.last_search);
          const episodeReleases = (tvInfo.releases_by_episode && tvInfo.releases_by_episode[epKey]) || [];
          const episodeDetailsId =
            'episode-details-' + requestId + '-' + season.season_number + '-' + ep.episode_number;
          const isStaged = ep.status === 'staged';
          const isComplete = isEpisodeComplete(ep);
          // Completed episodes collapse by default even when they have cached
          // releases — there is nothing left to act on. They remain manually
          // expandable, and captureDetailsAccordionState/restoreDetailsAccordionState
          // keeps a manual expansion across re-renders.
          const isOpen = !isComplete && (episodeReleases.length > 0 || isStaged);
          const noCachedHtml = searchFailed(searchKey)
            ? ''
            : '<div class="text-gray-500 text-sm py-2">No cached episode results yet. Search for new checks missing aired episodes; Full search refreshes all aired episode results.</div>';
          const cachedEpisodeRowsHtml = episodeReleases.length
            ? episodeReleases
                .map(function (r) {
                  return renderReleaseCard(r, requestId, { bucket: true });
                })
                .join('')
            : noCachedHtml;
          const stagedTorrent = isStaged
            ? stagedTorrentForEpisode(data.active_staged_torrents, season.season_number, ep.episode_number)
            : null;
          // When the staged item is a pack rather than this episode's own
          // release, the status badge says so ("staged via season pack").
          // Otherwise the row shows "Replace" on every cached candidate with
          // nothing on screen explaining what it would replace.
          const coveringPack =
            stagedTorrent && (stagedTorrent.target_scope || {}).type !== 'single_episode' ? stagedTorrent : null;
          const statusSuffix = coveringPack ? ' via ' + stagedScopeTypeLabel(coveringPack) : '';
          const statusLabel = EPISODE_STATUS[statusKey][0] + (statusKey === 'staged' ? statusSuffix : '');
          const episodeBucketHtml = cachedEpisodeRowsHtml;
          const showInlineActions = !isComplete;

          // Episodes read as divider-separated rows inside the season body
          // (see the wrapper's `divide-y`) rather than boxes nested in boxes;
          // only staged/open rows get a background tint.
          return (
            '<details id="' +
            episodeDetailsId +
            '" class="group rounded-xl ' +
            (isStaged ? 'bg-cyan-950/40' : 'open:bg-surface-900/60') +
            '" ontoggle="window.updateTvAccordionControls && window.updateTvAccordionControls()"' +
            (isOpen ? ' open' : '') +
            '>' +
            '<summary class="flex flex-wrap items-center gap-x-2 gap-y-1 cursor-pointer px-2 py-2 lg:px-3 hover:bg-surface-850/60 transition-colors">' +
            '<svg class="accordion-chevron w-3.5 h-3.5 text-gray-500 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7"/></svg>' +
            '<span class="text-xs font-mono text-gray-500 shrink-0">S' +
            String(season.season_number).padStart(2, '0') +
            'E' +
            String(ep.episode_number).padStart(2, '0') +
            '</span>' +
            '<span class="min-w-0 flex-1 basis-[55%] text-[13px] lg:text-sm text-white overflow-wrap-anywhere lg:basis-0">' +
            escapeHtml(ep.title || 'Untitled') +
            '</span>' +
            '<div class="flex min-w-0 flex-1 basis-[45%] flex-wrap items-center gap-x-2 gap-y-1 pl-5 lg:flex-none lg:basis-auto lg:pl-0">' +
            '<span class="badge ' +
            EPISODE_STATUS[statusKey][1] +
            '" data-episode-status="' +
            requestId +
            '-' +
            season.season_number +
            '-' +
            ep.episode_number +
            '" data-suffix="' +
            escapeHtml(statusSuffix) +
            '">' +
            escapeHtml(statusLabel) +
            '</span>' +
            (searchNote ? '<span class="text-[11px] text-gray-400">' + escapeHtml(searchNote) + '</span>' : '') +
            (ep.air_date
              ? '<span class="text-[11px] text-gray-500">Airs: ' + escapeHtml(ep.air_date) + '</span>'
              : '') +
            '</div>' +
            '<div class="ml-auto flex items-center justify-end gap-3 shrink-0">' +
            renderIconAction(
              'search',
              'Search S' +
                String(season.season_number).padStart(2, '0') +
                'E' +
                String(ep.episode_number).padStart(2, '0') +
                ' again',
              ' onclick="searchEpisode(' +
                requestId +
                ', ' +
                season.season_number +
                ', ' +
                ep.episode_number +
                '); event.preventDefault(); event.stopPropagation();"',
            ) +
            (showInlineActions
              ? '<button type="button" onclick="markEpisodeAvailable(' +
                requestId +
                ', ' +
                ep.id +
                '); event.stopPropagation();" class="shrink-0 text-xs text-brand-400 hover:text-brand-300">Mark Available</button>'
              : '') +
            '</div>' +
            '</summary>' +
            '<div id="episode-search-' +
            requestId +
            '-' +
            season.season_number +
            '-' +
            ep.episode_number +
            '" class="px-1 pb-2 pt-0.5 space-y-1.5 lg:pl-8 lg:pr-3 lg:pb-3">' +
            renderSearchStateLine(searchKey) +
            episodeBucketHtml +
            '</div>' +
            '</details>'
          );
        })
        .join('');
      const episodeListHtml = episodeHtml ? '<div class="divide-y divide-gray-700/40">' + episodeHtml + '</div>' : '';

      return (
        '<details id="season-details-' +
        requestId +
        '-' +
        season.season_number +
        '" class="group rounded-xl border border-gray-700/60 bg-surface-850" ontoggle="window.updateTvAccordionControls && window.updateTvAccordionControls()"' +
        (seasonHasStaged ? ' open' : '') +
        '>' +
        '<summary class="flex flex-col lg:gap-2 px-2.5 py-2 lg:px-5 lg:py-4 cursor-pointer hover:bg-surface-800 transition-colors">' +
        '<div class="flex flex-wrap items-center gap-x-3 gap-y-1.5 lg:flex-nowrap">' +
        '<svg class="accordion-chevron w-4 h-4 text-gray-500 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7"/></svg>' +
        '<span class="text-white font-medium text-[15px]">Season ' +
        season.season_number +
        '</span>' +
        '<span class="order-last min-w-0 basis-full text-xs text-gray-400 lg:order-none lg:basis-auto" data-season-counts="' +
        requestId +
        '-' +
        season.season_number +
        '">' +
        escapeHtml(seasonCountsText(requestId, season)) +
        '</span>' +
        packsChip +
        '<span class="lg:ml-auto shrink-0"><span class="badge ' +
        seasonBadgeClass +
        '">' +
        escapeHtml(season.status || 'unknown') +
        '</span></span>' +
        '<span class="ml-auto shrink-0 lg:ml-0">' +
        renderIconAction(
          'search',
          'Search Season ' + season.season_number + ' again',
          ' onclick="searchSeasonPacks(' +
            requestId +
            ', ' +
            season.season_number +
            '); event.preventDefault(); event.stopPropagation();"',
        ) +
        '</span>' +
        '</div>' +
        seasonLinks +
        '</summary>' +
        '<div class="px-1.5 pb-3 pt-2 lg:px-5 lg:pb-5 lg:pt-4 space-y-2.5 border-t border-gray-700/40">' +
        renderSeasonPacksDrawer(requestId, season, seasonPacks, seasonStagedPacks) +
        episodeListHtml +
        '</div>' +
        '</details>'
      );
    })
    .join('');

  const allSection =
    '<div class="space-y-3.5"' +
    renderPanelAttrs(requestId, 'all', scope) +
    '>' +
    panelToggle +
    seasonAccordion +
    '</div>';

  // ── Section: Season packs (per-season groups + multi-season group) ──
  const packsHelperRow =
    '<div class="flex flex-wrap items-center justify-between gap-2">' +
    '<span class="text-xs text-gray-500">Packs grouped by season. Coverage compares pack contents to episodes you still need.</span>' +
    '<button type="button" onclick="searchAllSeasonPacks(' +
    requestId +
    ', this)" class="rounded-md border border-gray-600/80 bg-surface-900/70 px-2.5 py-1 text-xs font-medium text-gray-200 transition-colors hover:border-brand-400/70 hover:bg-surface-800 hover:text-white">Search all seasons</button>' +
    '</div>';
  const seasonPackGroups = tvInfo.seasons
    .map(function (season) {
      return renderSeasonPackGroup(
        requestId,
        season,
        packsBySeason[season.season_number] || [],
        stagedPacksForSeason(data.active_staged_torrents, season.season_number),
      );
    })
    .join('');
  const seasonPacksSection =
    '<div class="space-y-3"' +
    renderPanelAttrs(requestId, 'season_packs', scope) +
    '>' +
    packsHelperRow +
    seasonPackGroups +
    renderMultiSeasonPackGroup(requestId, multiSeasonReleases, stagedMultiSeason) +
    '</div>';

  // ── Section: Complete series (flat list of complete-series releases) ──
  // Complete-series packs come back from the same broad multi-season query,
  // so the tab exposes that search rather than sending the user elsewhere.
  const completeSeriesHelperRow =
    '<div class="flex flex-wrap items-center justify-between gap-2">' +
    '<span class="text-xs text-gray-500">Packs covering every season. Searching also refreshes the multi-season pack group.</span>' +
    '<button type="button" onclick="searchMultiSeasonPacks(' +
    requestId +
    ')" class="rounded-md border border-gray-600/80 bg-surface-900/70 px-2.5 py-1 text-xs font-medium text-gray-200 transition-colors hover:border-brand-400/70 hover:bg-surface-800 hover:text-white">Search complete series</button>' +
    '</div>';
  const completeSeriesSection =
    '<div class="space-y-2"' +
    renderPanelAttrs(requestId, 'complete_series', scope) +
    '>' +
    completeSeriesHelperRow +
    renderSearchStateLine('multi:' + requestId) +
    renderStagedPackRows(stagedPacksMissingFromRows(stagedCompleteSeries, completeSeriesReleases)) +
    (completeSeriesReleases.length
      ? '<ul class="divide-y divide-gray-700/40 rounded-xl border border-gray-700/60 bg-surface-850">' +
        completeSeriesReleases
          .map(function (r) {
            return renderReleaseCard(r, requestId);
          })
          .join('') +
        '</ul>'
      : searchFailed('multi:' + requestId)
        ? ''
        : '<div class="text-gray-500 text-sm py-2">No complete-series results yet. Search complete series to fetch fresh results from your indexers.</div>') +
    '</div>';

  const stagedSection =
    '<div class="space-y-2"' +
    renderPanelAttrs(requestId, 'staged', scope) +
    '>' +
    renderStagedPanel(requestId, stagedItems, approvedItems) +
    '</div>';

  return (
    '<div class="space-y-3">' +
    tabBar +
    allSection +
    seasonPacksSection +
    completeSeriesSection +
    stagedSection +
    '</div>'
  );
}

export async function markEpisodeAvailable(requestId, episodeId) {
  try {
    var response = await fetch('/requests/' + requestId + '/episodes/' + episodeId + '/mark-available', {
      method: 'POST',
    });
    if (!response.ok) throw new Error('Server error: ' + response.status);
    await window.reloadOpenDetailsIfActive(requestId);
  } catch (e) {
    console.error('Failed to mark episode available:', e);
  }
}

export async function markSeasonAvailable(requestId, seasonId) {
  try {
    var response = await fetch('/requests/' + requestId + '/seasons/' + seasonId + '/mark-all-available', {
      method: 'POST',
    });
    if (!response.ok) throw new Error('Server error: ' + response.status);
    await window.reloadOpenDetailsIfActive(requestId);
  } catch (e) {
    console.error('Failed to mark season available:', e);
  }
}

// Queue a TV search. `onResults` paints the streamed rows; the details reload
// then rebuilds counts from the persisted data. Resolves when the search ends,
// with 'complete', 'error' or 'cancelled'.
function queueTvSearch(requestId, key, url, title, onResults) {
  return new Promise(function (resolve) {
    const accepted = window.startTvSearchProgress(
      url,
      title,
      async function (data) {
        try {
          // An incomplete search with no rows must not claim there are none.
          if (!data.warning || data.releases?.length) onResults(data.releases || []);
          await window.reloadOpenDetailsIfActive?.(requestId);
        } finally {
          resolve('complete');
        }
      },
      async function (data) {
        const outcome = data?.phase === 'cancelled' ? 'cancelled' : 'error';
        try {
          // Partial results may be saved. A cancelled search needs no reload.
          if (outcome === 'error') await window.reloadOpenDetailsIfActive?.(requestId);
        } finally {
          resolve(outcome);
        }
      },
      null,
      { key },
    );
    if (accepted === false) resolve();
  });
}

// Stream a per-season pack search into every pack container for that season:
// the inline drawer in the Episodes tab and the group in the Season packs tab.
export function searchSeasonPacks(requestId, seasonNumber) {
  const selector = '[data-season-pack-results="' + requestId + '-' + seasonNumber + '"]';
  if (!document.querySelector(selector)) return Promise.resolve();
  const drawer = document.getElementById('season-packs-details-' + requestId + '-' + seasonNumber);
  if (drawer) drawer.open = true;
  return queueTvSearch(
    requestId,
    'season:' + requestId + ':' + seasonNumber,
    '/requests/' + requestId + '/seasons/' + seasonNumber + '/season-packs/search/stream',
    'Season ' + seasonNumber + ' packs',
    function (results) {
      const releases = results.filter((r) => !isMultiSeasonRelease(r));
      const season = findDetailsSeason(requestId, seasonNumber);
      const rows = releases.length
        ? releases.map((r) => renderPackRow(r, requestId, season)).join('')
        : '<div class="text-gray-500 text-sm py-2">No season pack results found.</div>';
      document.querySelectorAll(selector).forEach((c) => {
        c.innerHTML = rows;
      });
    },
  );
}

// Stream a multi-season pack search into the "Multi-season packs" group.
export function searchMultiSeasonPacks(requestId) {
  const selector = '[data-multi-season-pack-results="' + requestId + '"]';
  if (!document.querySelector(selector)) return Promise.resolve();
  return queueTvSearch(
    requestId,
    'multi:' + requestId,
    '/requests/' + requestId + '/multi-season-packs/search/stream',
    'Multi-season packs',
    function (releases) {
      const rows = releases.length
        ? releases.map((r) => renderPackRow(r, requestId, null)).join('')
        : '<div class="text-gray-500 text-sm py-2">No multi-season or complete-series results found.</div>';
      document.querySelectorAll(selector).forEach((c) => {
        c.innerHTML = rows;
      });
    },
  );
}

// "Search all seasons" in the Season packs tab: run the per-season pack
// searches sequentially (each one streams progress and reloads the modal),
// then the broad multi-season/complete-series query, which no per-season sweep
// can surface.
export async function searchAllSeasonPacks(requestId, btn = null) {
  var data = window.currentDetailsData;
  var seasons = ((data && data.tv_info && data.tv_info.seasons) || []).filter(isSeasonPackEligible);
  if (!seasons.length) return;
  var originalText = btn ? btn.textContent : '';
  if (btn) {
    btn.disabled = true;
    btn.textContent = 'Searching…';
  }
  try {
    for (var i = 0; i < seasons.length; i++) {
      if ((await searchSeasonPacks(requestId, seasons[i].season_number)) === 'cancelled') return;
    }
    await searchMultiSeasonPacks(requestId);
  } finally {
    // The modal re-renders after each search, so the original button node is
    // usually gone; only restore it if it is still attached.
    if (btn && btn.isConnected) {
      btn.disabled = false;
      btn.textContent = originalText;
    }
  }
}

export async function searchEpisode(requestId, seasonNumber, episodeNumber) {
  const suffix = requestId + '-' + seasonNumber + '-' + episodeNumber;
  if (!document.getElementById('episode-search-' + suffix)) return;
  const details = document.getElementById('episode-details-' + suffix);
  if (details) details.open = true;
  const episodeLabel = 'S' + String(seasonNumber).padStart(2, '0') + 'E' + String(episodeNumber).padStart(2, '0');
  await queueTvSearch(
    requestId,
    episodeSearchKey(requestId, seasonNumber, episodeNumber),
    '/requests/' + requestId + '/seasons/' + seasonNumber + '/episodes/' + episodeNumber + '/search/stream',
    episodeLabel,
    function (releases) {
      // Look the container up now: a re-render may have replaced it.
      const container = document.getElementById('episode-search-' + suffix);
      if (!container) return;
      container.innerHTML =
        releases.map((r) => renderReleaseCard(r, requestId, { bucket: true })).join('') ||
        '<div class="text-gray-500 text-sm py-2">No results found for this episode.</div>';
    },
  );
}

// The episode row a button sits in, if any. Read it before a request, because a
// re-render can detach the button.
function enclosingEpisodeRowId(btn) {
  return btn?.closest?.('details[id^="episode-details-"]')?.id || null;
}

// Call before the details refresh, which keeps the rows as it finds them.
function collapseEpisodeRow(id) {
  const row = id ? document.getElementById(id) : null;
  if (row) row.open = false;
}

async function submitReleaseAction(btn, approveNow = false) {
  const url = btn.dataset.stageUrl;
  const fields = JSON.parse(btn.dataset.stageFields || '{}');
  const requestId = dashboardState.currentRequestId;
  const downloadedEpisodeRowId = approveNow ? enclosingEpisodeRowId(btn) : null;
  btn.disabled = true;
  btn.setAttribute('aria-busy', 'true');
  btn.classList.add('opacity-50');
  const restoreButton = () => {
    btn.disabled = false;
    btn.removeAttribute('aria-busy');
    btn.classList.remove('opacity-50');
  };
  try {
    const formData = new FormData();
    for (const [key, value] of Object.entries(fields)) {
      formData.append(key, String(value));
    }
    if (approveNow) formData.append('approve_now', 'true');
    const { response: resp, cancelled } = await postWithConfirm(
      url,
      formData,
      promptEachWarning('Continue with this exact release?', approveNow ? 'Download anyway' : 'Stage anyway'),
    );
    if (cancelled) {
      restoreButton();
      btn.focus();
      return;
    }
    if (!resp.ok) {
      const errData = await resp.json().catch(() => null);
      throw new Error(errData?.detail || errData?.message || `HTTP ${resp.status}`);
    }
    const payload = await resp.json().catch(() => ({}));
    window.showToast(payload.message || (approveNow ? 'Release approved and sent' : 'Active staged selection updated'));
    collapseEpisodeRow(downloadedEpisodeRowId);
    await Promise.all([
      window.refreshStagedTabData ? window.refreshStagedTabData() : Promise.resolve(),
      requestId ? window.reloadOpenDetailsIfActive?.(requestId) : Promise.resolve(),
    ]);
  } catch (err) {
    restoreButton();
    window.showToast('Error: ' + err.message);
  }
}

export async function stageRelease(btn) {
  return submitReleaseAction(btn, false);
}

export async function approveRelease(btn) {
  return submitReleaseAction(btn, true);
}

export async function rejectRelease(btn, requestId, releaseId) {
  btn.disabled = true;
  btn.setAttribute('aria-busy', 'true');
  btn.classList.add('opacity-50');
  try {
    const response = await fetch('/requests/' + requestId + '/releases/' + releaseId + '/reject', {
      method: 'POST',
      headers: { Accept: 'application/json' },
    });
    if (!response.ok) {
      const errorData = await response.json().catch(() => null);
      throw new Error(errorData?.detail || errorData?.message || `HTTP ${response.status}`);
    }
    const payload = await response.json().catch(() => ({}));
    window.showToast(payload.message || 'Release rejected');
    await window.reloadOpenDetailsIfActive?.(requestId);
  } catch (err) {
    btn.disabled = false;
    btn.removeAttribute('aria-busy');
    btn.classList.remove('opacity-50');
    window.showToast('Error: ' + err.message);
  }
}

export async function stageIndividualEpisodes(btn, requestId, seasonNumber) {
  const originalText = btn.textContent;
  btn.disabled = true;
  btn.textContent = 'Staging…';
  try {
    const actionUrl = '/requests/' + requestId + '/seasons/' + seasonNumber + '/stage-individual-episodes';
    const formData = new FormData();
    const { response: resp, cancelled } = await postWithConfirm(
      actionUrl,
      formData,
      promptEachWarning('Continue?', 'Stage anyway'),
    );
    if (cancelled) {
      btn.disabled = false;
      btn.textContent = originalText;
      btn.focus();
      return;
    }
    if (!resp.ok) {
      const errData = await resp.json().catch(() => null);
      throw new Error(errData?.detail || `HTTP ${resp.status}`);
    }
    const payload = await resp.json().catch(() => ({}));
    window.showToast(payload.message || 'Individual episode releases staged');
    window.refreshStagedTabData();
    await window.reloadOpenDetailsIfActive?.(requestId);
  } catch (err) {
    btn.disabled = false;
    btn.textContent = originalText;
    window.showToast('Error: ' + err.message);
  }
}

// Inline Approve/Discard on a staged release. Refreshes the staged tab and the
// open details modal in place. Approving from an episode row closes that row;
// other expanded rows, scroll and tab stay as they are.
export async function inlineStagedAction(actionUrl, btn = null) {
  const torrentId = Number(actionUrl.match(/\/staged\/(\d+)\//)?.[1] || 0);
  const requestId = dashboardState.currentRequestId;
  if (busyStagedIds.has(torrentId) || busyBulkRequests.has(requestId)) return;
  const originalContent = btn ? btn.innerHTML : '';
  const approvedEpisodeRowId = actionUrl.endsWith('/approve') ? enclosingEpisodeRowId(btn) : null;
  if (torrentId) busyStagedIds.add(torrentId);
  if (btn) {
    btn.disabled = true;
    btn.setAttribute?.('aria-busy', 'true');
    btn.innerHTML = '<span aria-hidden="true">…</span>';
  }
  const restoreButton = () => {
    if (!btn) return;
    btn.disabled = false;
    btn.removeAttribute?.('aria-busy');
    btn.innerHTML = originalContent;
  };
  try {
    const formData = new FormData();
    formData.append('redirect_to', '/?tab=staged');
    const { response, cancelled } = await postWithConfirm(
      actionUrl,
      formData,
      promptEachWarning('Approve anyway?', 'Approve anyway'),
    );
    if (cancelled) {
      restoreButton();
      return;
    }
    if (!response.ok) {
      const errorData = await response.json().catch(() => null);
      throw new Error(errorData?.detail || errorData?.message || `Server error: ${response.status}`);
    }
    const data = await response.json().catch(() => ({}));
    collapseEpisodeRow(approvedEpisodeRowId);
    await refreshAfterStagedAction(requestId, data);
    window.showToast(data.message || 'Staged torrent updated');
  } catch (err) {
    restoreButton();
    window.showToast('Error: ' + err.message);
  } finally {
    busyStagedIds.delete(torrentId);
    syncStagedControls(requestId);
  }
}

export function captureDetailsAccordionState() {
  const state = {};
  document.querySelectorAll('#request-details-releases details[id]').forEach(function (details) {
    state[details.id] = !!details.open;
  });
  return state;
}

export function restoreDetailsAccordionState(state) {
  if (!state) return;
  document.querySelectorAll('#request-details-releases details[id]').forEach(function (details) {
    if (Object.prototype.hasOwnProperty.call(state, details.id)) {
      details.open = !!state[details.id];
    }
  });
  updateTvAccordionControls();
}

function tvDetailsNodesForRequest(requestId) {
  return Array.from(
    document.querySelectorAll(
      '#request-details-releases details[id^="season-details-' +
        requestId +
        '-"], #request-details-releases details[id^="episode-details-' +
        requestId +
        '-"], #request-details-releases details[id^="season-packs-details-' +
        requestId +
        '-"]',
    ),
  );
}

function tvSeasonNodes(requestId, seasonNumber) {
  return Array.from(
    document.querySelectorAll(
      '#season-details-' +
        requestId +
        '-' +
        seasonNumber +
        ', #season-packs-details-' +
        requestId +
        '-' +
        seasonNumber +
        ', #request-details-releases details[id^="episode-details-' +
        requestId +
        '-' +
        seasonNumber +
        '-"]',
    ),
  );
}

function setTvAccordionNodesOpen(nodes, open) {
  nodes.forEach(function (details) {
    details.open = open;
  });
  updateTvAccordionControls();
}

export function toggleTvDetailsAll(requestId) {
  var nodes = tvDetailsNodesForRequest(requestId);
  var shouldOpen = nodes.some(function (details) {
    return !details.open;
  });
  setTvAccordionNodesOpen(nodes, shouldOpen);
}

export function toggleTvSeasonDetails(requestId, seasonNumber) {
  var nodes = tvSeasonNodes(requestId, seasonNumber);
  var shouldOpen = nodes.some(function (details) {
    return !details.open;
  });
  setTvAccordionNodesOpen(nodes, shouldOpen);
}

export function focusTvEpisode(requestId, seasonNumber, episodeNumber) {
  if (!requestId || !seasonNumber || !episodeNumber) return;
  const seasonDetails = document.getElementById('season-details-' + requestId + '-' + seasonNumber);
  const targetDetails = document.getElementById(
    'episode-details-' + requestId + '-' + seasonNumber + '-' + episodeNumber,
  );
  if (!seasonDetails || !targetDetails) return;
  window.setDetailsScope?.(requestId, 'all');
  document
    .querySelectorAll('#request-details-releases details[id^="episode-details-' + requestId + '-"]')
    .forEach(function (details) {
      details.open = details === targetDetails;
    });
  seasonDetails.open = true;
  targetDetails.open = true;
  if (targetDetails.scrollIntoView) {
    targetDetails.scrollIntoView({ block: 'nearest' });
  }
  updateTvAccordionControls();
}

export function focusStagedTvScope(requestId, scope) {
  if (!scope || scope.type !== 'single_episode') return;
  focusTvEpisode(requestId, scope.season_number, scope.episode_number);
}

function parseSingleEpisodeScopeFromTitle(title) {
  const match = String(title || '').match(/S(\d{1,2})E(\d{1,2})/i);
  if (!match) return null;
  return {
    type: 'single_episode',
    season_number: Number(match[1]),
    episode_number: Number(match[2]),
  };
}

export function openStagedRequestDetailsFromElement(element) {
  const requestId = Number(element?.dataset?.requestId || 0);
  if (!requestId) return;
  const focusTvScope = parseSingleEpisodeScopeFromTitle(element.dataset.title || element.textContent || '');
  window.openRequestDetails(requestId, null, { focusTvScope });
}

export function updateTvAccordionControls() {
  document.querySelectorAll('[data-tv-accordion-toggle]').forEach(function (button) {
    var requestId = button.dataset.requestId;
    var nodes =
      button.dataset.tvAccordionToggle === 'season'
        ? tvSeasonNodes(requestId, button.dataset.seasonNumber)
        : tvDetailsNodesForRequest(requestId);
    var allOpen =
      nodes.length > 0 &&
      nodes.every(function (details) {
        return details.open;
      });
    button.textContent = allOpen ? 'Collapse all' : 'Expand all';
    button.setAttribute('aria-expanded', allOpen ? 'true' : 'false');
  });
}

// Temporary compatibility facade for HTML onclick handlers and unconverted modules.
Object.assign(window, {
  renderReleaseCard,
  renderSearchLoadingState,
  renderMovieSearchLoadingState,
  renderSeasonAccordion,
  showCountsText,
  formatRelativePublishAge,
  isEpisodeComplete,
  markEpisodeAvailable,
  markSeasonAvailable,
  searchSeasonPacks,
  searchMultiSeasonPacks,
  searchAllSeasonPacks,
  searchEpisode,
  stageRelease,
  approveRelease,
  rejectRelease,
  stageIndividualEpisodes,
  inlineStagedAction,
  bulkDetailsStagedAction,
  toggleDetailsStagedSelection,
  toggleDetailsStagedAll,
  syncSearchIndicators,
  showDetailsTab,
  handleDetailsTabKey,
  focusTvEpisode,
  focusStagedTvScope,
  openStagedRequestDetailsFromElement,
  captureDetailsAccordionState,
  restoreDetailsAccordionState,
  toggleTvDetailsAll,
  toggleTvSeasonDetails,
  updateTvAccordionControls,
});
