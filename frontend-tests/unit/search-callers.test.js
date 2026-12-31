import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cancelActiveSearch, closeSearchProgress } from '../../frontend-src/dashboard/search_sse.ts';
import { searchTvRequest } from '../../frontend-src/dashboard/details.ts';
import { searchAllSeasonPacks, searchEpisode } from '../../frontend-src/dashboard/releases.ts';
import { dashboardState } from '../../frontend-src/dashboard/core/state.js';

const sources = [];
class FakeEventSource {
  constructor(url) {
    this.url = url;
    this.close = vi.fn();
    sources.push(this);
  }
}

const emit = (source, payload) => source.onmessage({ data: JSON.stringify(payload) });

describe('search callers', () => {
  beforeEach(() => {
    sources.length = 0;
    globalThis.EventSource = FakeEventSource;
    globalThis.fetch = vi.fn(async () => ({ ok: true, json: async () => ({ tv_info: { seasons: [] } }) }));
    window.reloadOpenDetailsIfActive = vi.fn(async () => {});
    window.isTvScopeSearchRunning = false;
    dashboardState.currentRequestId = 1;
    document.body.innerHTML = `
      <section id="search-progress-panel"></section>
      <div data-season-pack-results="1-1"></div>
      <div data-season-pack-results="1-2"></div>
      <div data-search-state="1:1:1"></div>
      <div id="episode-search-1-1-1"></div>`;
    window.currentDetailsData = {
      tv_info: { seasons: [1, 2].map((season_number) => ({ season_number, episodes: [] })) },
    };
  });

  afterEach(() => {
    closeSearchProgress();
    vi.unstubAllGlobals();
  });

  it('stops searching all seasons when one is cancelled', async () => {
    const done = searchAllSeasonPacks(1);

    cancelActiveSearch();
    await done;

    expect(sources).toHaveLength(1);
  });

  it('starts a full TV search again after a cancelled one', async () => {
    await searchTvRequest('full');
    cancelActiveSearch();

    await searchTvRequest('full');

    expect(sources.filter((source) => source.url.includes('search_mode=full'))).toHaveLength(2);
  });

  it('does not report an incomplete search with no rows as having no results', async () => {
    const done = searchEpisode(1, 1, 1);

    emit(sources[0], { phase: 'complete', releases: [], warning: '1 of 2 indexer queries failed' });
    await done;

    expect(document.body.textContent).not.toContain('No results');
  });
});
