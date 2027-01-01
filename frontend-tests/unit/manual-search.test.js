import { beforeEach, describe, expect, it, vi } from 'vitest';
import { refreshCurrentTabContent } from '../../frontend-src/dashboard/core.ts';
import { initManualSearch, isHdrTitle, runManualSearch } from '../../frontend-src/dashboard/manual_search.ts';

const release = (overrides = {}) => ({
  title: 'Dune 2021 2160p',
  size: '20 GB',
  size_bytes: 20,
  seeders: 5,
  leechers: 0,
  indexer: 'idx',
  resolution: '2160p',
  codec: null,
  release_group: null,
  uploaded_by: null,
  info_hash: null,
  score: 10,
  passed: true,
  rejection_reason: null,
  download_url: 'http://example.test/dl',
  magnet_url: null,
  publish_date: null,
  ...overrides,
});

const json = (body, status = 200) => new Response(JSON.stringify(body), { status });

const byId = (id) => document.getElementById(id);
const titles = () => byId('manual-search-results').textContent;
const button = () => byId('manual-search-results').querySelector('button');

function search(query = 'dune') {
  byId('manual-search-query').value = query;
  return runManualSearch();
}

describe('manual search', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <div id="content-search" class="tab-content">
        <form><input id="manual-search-query"><select id="manual-search-type"><option value="movie">Movie</option></select></form>
        <div id="manual-search-controls" class="hidden">
          <select id="manual-search-resolution"><option value="">All</option></select>
          <input type="checkbox" id="manual-search-hdr">
          <select id="manual-search-sort"><option value="score">Score</option><option value="seeders">Seeders</option></select>
          <span id="manual-search-count"></span>
        </div>
        <div id="manual-search-results"></div>
      </div>`;
    initManualSearch();
    window.showToast = vi.fn();
    window.siftarrConfirm = vi.fn();
  });

  it.each(['HDR', 'HDR10', 'HDR10+', 'HDR10Plus', 'DV', 'DoVi', 'Dolby Vision', 'Dolby.Vision'])(
    'treats %s as an HDR token',
    (token) => expect(isHdrTitle(`Film.2160p.${token}.x265`)).toBe(true),
  );

  it.each(['Film 1080p HDRip', 'Film DVDRip', 'Advent 1080p', 'Film HDR1080'])('does not treat %s as HDR', (title) =>
    expect(isHdrTitle(title)).toBe(false),
  );

  it('shows indexer text as text, not markup', async () => {
    const hostile = '"><img src=x onerror="window.pwned=1">';
    global.fetch = vi
      .fn()
      .mockResolvedValue(
        json({ releases: [release({ title: hostile, indexer: hostile, passed: false, rejection_reason: hostile })] }),
      );

    await search();

    expect(byId('manual-search-results').querySelector('img')).toBeNull();
    expect(titles()).toContain(hostile);
  });

  it('resends a confirmed download and keeps it marked as sent after filtering', async () => {
    global.fetch = vi
      .fn()
      .mockResolvedValueOnce(json({ releases: [release({ seeders: null })] }))
      .mockResolvedValueOnce(json({ detail: { warnings: [{ code: 'rules', message: 'Fails rules' }] } }, 409))
      .mockResolvedValueOnce(json({ status: 'ok', message: 'Sent' }));
    window.siftarrConfirm.mockResolvedValue(true);

    await search();
    button().click();
    await vi.waitFor(() => expect(window.showToast).toHaveBeenCalledWith('Sent'));

    const body = fetch.mock.calls[2][1].body;
    expect(body.get('confirm_rules')).toBe('true');
    expect(body.get('media_type')).toBe('movie');
    expect(body.get('size')).toBe('20');
    expect(body.has('seeders')).toBe(false);
    byId('manual-search-sort').dispatchEvent(new Event('change', { bubbles: true }));
    expect(button().disabled).toBe(true);
    expect(button().textContent).toBe('Sent');
  });

  it.each([
    ['cancelled', json({ detail: { warnings: [{ code: 'seeders', message: 'Few seeders' }] } }, 409)],
    ['failed', json({ detail: 'qBittorrent is down' }, 502)],
  ])('re-enables the button when a download is %s', async (_name, response) => {
    global.fetch = vi
      .fn()
      .mockResolvedValueOnce(json({ releases: [release()] }))
      .mockResolvedValueOnce(response);
    window.siftarrConfirm.mockResolvedValue(false);

    await search();
    button().click();
    expect(button().disabled).toBe(true);

    await vi.waitFor(() => expect(button().disabled).toBe(false));
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it('ignores a response that arrives after a newer search', async () => {
    let finishFirst;
    global.fetch = vi
      .fn()
      .mockReturnValueOnce(new Promise((resolve) => (finishFirst = resolve)))
      .mockResolvedValueOnce(json({ releases: [release({ title: 'Newer result' })] }));

    const first = search('old');
    await search('new');
    finishFirst(json({ releases: [release({ title: 'Older result' })] }));
    await first;

    expect(titles()).toContain('Newer result');
    expect(titles()).not.toContain('Older result');
  });

  it('keeps the query and results through a live tab refresh', async () => {
    global.fetch = vi
      .fn()
      .mockResolvedValueOnce(json({ releases: [release()] }))
      .mockResolvedValueOnce(new Response('<div id="content-search"></div>'));
    window.saveTabState = () => () => {};

    await search();
    await refreshCurrentTabContent();

    expect(byId('manual-search-query').value).toBe('dune');
    expect(titles()).toContain('Dune 2021 2160p');
  });
});
