import { beforeEach, describe, expect, it, vi } from 'vitest';
import { bulkDetailsStagedAction, inlineStagedAction } from '../../frontend-src/dashboard/releases.ts';
import { openRequestDetails, setDetailsScope } from '../../frontend-src/dashboard/details.ts';

const torrent = (id, status, episode) => ({
  id,
  status,
  title: `Release ${id}`,
  target_scope: { type: 'single_episode', season_number: 1, episode_number: episode },
});

const details = () => ({
  request: { id: 9, title: 'Show', media_type: 'tv', status: 'pending' },
  releases: [],
  active_staged_torrents: [torrent(3, 'staged', 3), torrent(1, 'staged', 1), torrent(2, 'approved', 2)],
  tv_info: {
    seasons: [
      {
        id: 1,
        season_number: 1,
        episodes: [1, 2, 3].map((n) => ({ id: n, episode_number: n, title: `Ep ${n}`, status: 'pending' })),
      },
    ],
    releases_by_episode: {},
    releases_by_season: {},
  },
});

const json = (body) => new Response(JSON.stringify(body), { status: 200 });
const episodeRow = (n) => document.getElementById(`episode-details-9-1-${n}`);
const stagedPanel = () => document.getElementById('scope-staged-9');

describe('details modal staging', () => {
  let bulkResponse;

  beforeEach(async () => {
    document.body.innerHTML = `
      <div id="request-details-modal" class="hidden">
        <h2 id="request-details-title"></h2><p id="request-details-meta"></p><p id="request-details-overview"></p>
        <div id="release-controls"></div><div id="request-details-releases"></div>
      </div>`;
    window.showToast = vi.fn();
    window.refreshStagedTabData = vi.fn();
    window.detailsControlState = window.detailsControlState || {};
    bulkResponse = { processed: 1, failed: [{ id: 3, title: 'Release 3', error: 'qBittorrent offline' }] };
    globalThis.fetch = vi.fn(async (url) => {
      if (url === '/staged/bulk') return json(bulkResponse);
      if (url.startsWith('/requests/9/details')) return json(details());
      return json({});
    });
    await openRequestDetails(9);
  });

  it('shows episode counts instead of the single request status in the TV header', async () => {
    const data = details();
    ['downloading', 'staged', 'available'].forEach((status, i) => {
      data.tv_info.seasons[0].episodes[i].status = status;
    });
    globalThis.fetch = vi.fn(async (url) => json(url.startsWith('/requests/9/details') ? data : {}));

    await openRequestDetails(9);

    expect(document.getElementById('request-details-meta').textContent).toBe('TV · 1 downloading · 1 staged');
  });

  it('keeps expanded rows, scroll position and the active tab after a staging action', async () => {
    episodeRow(2).open = true;
    setDetailsScope(9, 'staged');
    document.getElementById('request-details-releases').scrollTop = 120;

    await inlineStagedAction('/staged/1/approve');

    expect(episodeRow(2).open).toBe(true);
    expect(episodeRow(1).open).toBe(false);
    expect(document.getElementById('request-details-releases').scrollTop).toBe(120);
    expect(stagedPanel().hidden).toBe(false);
    expect(document.getElementById('details-tab-staged-9').getAttribute('aria-selected')).toBe('true');
  });

  it('offers only staged items for review and posts the selected ids', async () => {
    const boxes = () => Array.from(stagedPanel().querySelectorAll('input[value]'));
    expect(boxes().map((box) => box.value)).toEqual(['1', '3']);
    expect(stagedPanel().querySelector('[data-staged-downloading]').textContent).toContain('Release 2');

    // jsdom inline handlers cannot see module globals, so call the handler directly.
    boxes().forEach((box) => {
      box.checked = true;
      window.toggleDetailsStagedSelection(9, box);
    });
    const first = bulkDetailsStagedAction(9, 'approve');
    const duplicate = bulkDetailsStagedAction(9, 'approve');
    await Promise.all([first, duplicate]);

    const posts = fetch.mock.calls.filter(([url]) => url === '/staged/bulk');
    expect(posts).toHaveLength(1);
    expect(posts[0][1].body.get('action')).toBe('approve');
    expect(posts[0][1].body.getAll('torrent_ids')).toEqual(['1', '3']);
    expect(window.showToast).toHaveBeenCalledWith(expect.stringContaining('qBittorrent offline'));
    // The failed item stays selected; the processed one does not.
    expect(
      boxes()
        .filter((box) => box.checked)
        .map((box) => box.value),
    ).toEqual(['3']);
    expect(window.refreshStagedTabData).toHaveBeenCalled();
  });
});
