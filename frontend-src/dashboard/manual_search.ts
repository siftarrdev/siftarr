// Manual search tab: query the indexers for any title and download a release
// directly, without a request.
import { escapeHtml, postWithConfirm, promptEachWarning } from './core.js';
import { formatRelativePublishAge, renderSearchLoadingState } from './releases.js';

declare global {
  interface Window {
    showToast: (message: string) => void;
  }
}

export interface ManualRelease {
  title: string;
  size: string;
  size_bytes: number;
  seeders: number | null;
  leechers: number | null;
  indexer: string | null;
  resolution: string | null;
  codec: string | null;
  release_group: string | null;
  uploaded_by: string | null;
  info_hash: string | null;
  score: number;
  passed: boolean;
  rejection_reason: string | null;
  download_url: string | null;
  magnet_url: string | null;
  publish_date: string | null;
}

type SortKey = 'score' | 'size' | 'seeders' | 'newest';

// Whole tokens only, so "HDRip" and "DVDRip" do not match.
const HDR_TOKEN = /(?<![a-z0-9])(?:HDR(?:10(?:\+|Plus)?)?|DV|DoVi|Dolby[ ._-]?Vision)(?![a-z0-9])/i;

export function isHdrTitle(title: string): boolean {
  return HDR_TOKEN.test(title);
}

const published = (release: ManualRelease): number => Date.parse(release.publish_date ?? '') || 0;

// Highest first. Unknown seeder counts sort after zero.
const SORT_VALUES: Record<SortKey, (release: ManualRelease) => number> = {
  score: (release) => release.score,
  size: (release) => release.size_bytes,
  seeders: (release) => release.seeders ?? -1,
  newest: published,
};

let releases: ManualRelease[] = [];
let mediaType = 'movie';
let searchSequence = 0;
// Keyed by release object, so the state follows a release through re-sorting and filtering.
const downloads = new WeakMap<ManualRelease, 'sending' | 'sent'>();

function element<T extends HTMLElement = HTMLElement>(id: string): T | null {
  return document.getElementById(id) as T | null;
}

const DOWNLOAD_LABELS = { idle: 'Download', sending: 'Sending…', sent: 'Sent' };

function renderRelease(release: ManualRelease, index: number): string {
  const state = downloads.get(release) ?? 'idle';
  const hasSource = Boolean(release.download_url || release.magnet_url);
  const meta = [
    release.resolution,
    release.size,
    release.seeders === null ? 'Unknown seeders' : `${release.seeders} ${release.seeders === 1 ? 'seeder' : 'seeders'}`,
    release.indexer,
    formatRelativePublishAge(release.publish_date),
  ]
    .filter(Boolean)
    .map((part) => `<span>${escapeHtml(part)}</span>`)
    .join('<span class="text-gray-600">·</span>');
  const rejection = release.passed
    ? ''
    : `<div class="text-[11px] font-semibold text-red-400 overflow-wrap-anywhere">Rejected: ${escapeHtml(release.rejection_reason || 'fails the current rules')}</div>`;

  return (
    '<li class="flex flex-wrap items-start gap-3 px-3 py-3 lg:flex-nowrap lg:items-center lg:gap-4 lg:px-4">' +
    `<div class="w-10 shrink-0 text-right text-xl font-bold leading-none tabular-nums ${release.passed ? 'text-emerald-400' : 'text-gray-200'}" title="Score">${escapeHtml(release.score)}</div>` +
    '<div class="min-w-0 flex-1 basis-[70%] lg:basis-auto">' +
    `<div class="text-[13px] font-medium leading-snug text-white overflow-wrap-anywhere">${escapeHtml(release.title)}</div>` +
    `<div class="flex flex-wrap items-center gap-1.5 text-[11px] leading-tight text-gray-400">${meta}</div>` +
    rejection +
    '</div>' +
    `<button type="button" class="btn-primary btn-sm ml-auto shrink-0" data-release-index="${index}"` +
    (hasSource ? '' : ' title="No download source available"') +
    (hasSource && state === 'idle' ? '' : ' disabled') +
    `>${DOWNLOAD_LABELS[state]}</button>` +
    '</li>'
  );
}

function renderResults(): void {
  const results = element('manual-search-results');
  const count = element('manual-search-count');
  if (!results || !count) return;

  const resolution = element<HTMLSelectElement>('manual-search-resolution')?.value ?? '';
  const hdrOnly = element<HTMLInputElement>('manual-search-hdr')?.checked ?? false;
  const sortValue = SORT_VALUES[(element<HTMLSelectElement>('manual-search-sort')?.value ?? 'score') as SortKey];

  // The index into `releases` identifies a release in the markup.
  const shown = releases
    .map((release, index) => ({ release, index }))
    .filter(({ release }) => !resolution || release.resolution === resolution)
    .filter(({ release }) => !hdrOnly || isHdrTitle(release.title))
    .sort((a, b) => sortValue(b.release) - sortValue(a.release));

  element('manual-search-controls')?.classList.toggle('hidden', releases.length === 0);
  count.textContent = releases.length ? `${shown.length} of ${releases.length} releases` : '';

  if (!shown.length) {
    const message = releases.length ? 'No releases match these filters.' : 'No releases found.';
    results.innerHTML = `<div class="card px-4 py-6 text-sm text-gray-500">${message}</div>`;
    return;
  }
  results.innerHTML =
    '<ul class="card divide-y divide-gray-700/40 overflow-hidden">' +
    shown.map(({ release, index }) => renderRelease(release, index)).join('') +
    '</ul>';
}

function fillResolutions(): void {
  const select = element<HTMLSelectElement>('manual-search-resolution');
  if (!select) return;
  const previous = select.value;
  const values = [...new Set(releases.flatMap((release) => release.resolution ?? []))].sort(
    (a, b) => parseInt(b, 10) - parseInt(a, 10),
  );
  select.replaceChildren(new Option('All resolutions', ''), ...values.map((value) => new Option(value, value)));
  select.value = values.includes(previous) ? previous : '';
}

function errorMessage(body: unknown, status: number): string {
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    const messages = detail.map((item: { msg?: string }) => item?.msg).filter(Boolean);
    if (messages.length) return messages.join('; ');
  }
  return `Server error: ${status}`;
}

export async function runManualSearch(): Promise<void> {
  const query = element<HTMLInputElement>('manual-search-query')?.value.trim();
  const results = element('manual-search-results');
  if (!query || !results) return;

  const sequence = ++searchSequence;
  const type = element<HTMLSelectElement>('manual-search-type')?.value ?? 'movie';
  releases = [];
  element('manual-search-controls')?.classList.add('hidden');
  results.innerHTML = renderSearchLoadingState('Searching indexers…');

  try {
    const params = new URLSearchParams({ query, media_type: type });
    const response = await fetch(`/manual-search/results?${params}`, { headers: { Accept: 'application/json' } });
    const body = await response.json().catch(() => null);
    if (sequence !== searchSequence) return;
    if (!response.ok) throw new Error(errorMessage(body, response.status));
    releases = (body as { releases: ManualRelease[] }).releases;
    mediaType = type;
    fillResolutions();
    renderResults();
  } catch (error) {
    if (sequence !== searchSequence) return;
    const message = error instanceof Error ? error.message : 'Unknown error';
    results.innerHTML = `<div role="alert" class="card px-4 py-6 text-sm text-red-400">Search failed: ${escapeHtml(message)}</div>`;
  }
}

const DOWNLOAD_FIELDS = [
  'seeders',
  'leechers',
  'indexer',
  'download_url',
  'magnet_url',
  'info_hash',
  'publish_date',
  'resolution',
  'codec',
  'release_group',
  'uploaded_by',
] as const;

// Update one button in place. A newer search may have removed the release.
function paintDownload(release: ManualRelease): void {
  const index = releases.indexOf(release);
  if (index < 0) return;
  const button = element('manual-search-results')?.querySelector<HTMLButtonElement>(`[data-release-index="${index}"]`);
  if (!button) return;
  const state = downloads.get(release) ?? 'idle';
  button.disabled = state !== 'idle';
  button.textContent = DOWNLOAD_LABELS[state];
}

async function downloadRelease(release: ManualRelease): Promise<void> {
  if (downloads.has(release)) return;
  downloads.set(release, 'sending');
  paintDownload(release);

  const formData = new FormData();
  formData.append('media_type', mediaType);
  formData.append('title', release.title);
  formData.append('size', String(release.size_bytes));
  for (const field of DOWNLOAD_FIELDS) {
    const value = release[field];
    if (value !== null && value !== undefined) formData.append(field, String(value));
  }

  try {
    const { response, cancelled } = await postWithConfirm(
      '/manual-search/download',
      formData,
      promptEachWarning('Download anyway?', 'Download anyway'),
    );
    if (cancelled) {
      downloads.delete(release);
    } else {
      const body = await response.json().catch(() => null);
      if (!response.ok) throw new Error(errorMessage(body, response.status));
      downloads.set(release, 'sent');
      window.showToast((body as { message?: string } | null)?.message || 'Sent to qBittorrent.');
    }
  } catch (error) {
    downloads.delete(release);
    window.showToast(`Download failed: ${error instanceof Error ? error.message : 'Unknown error'}`);
  }
  paintDownload(release);
}

export function initManualSearch(): void {
  const panel = element('content-search');
  if (!panel) return;

  panel.addEventListener('submit', (event) => {
    event.preventDefault();
    void runManualSearch();
  });
  panel.addEventListener('change', (event) => {
    if ((event.target as HTMLElement).closest('#manual-search-controls')) renderResults();
  });
  panel.addEventListener('click', (event) => {
    const button = (event.target as HTMLElement).closest<HTMLButtonElement>('button[data-release-index]');
    const release = button && releases[Number(button.dataset.releaseIndex)];
    if (release) void downloadRelease(release);
  });
}
