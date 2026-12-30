import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  closeSearchProgress,
  getSearchState,
  startSearchProgress,
  startTvSearchProgress,
} from '../../frontend-src/dashboard/search_sse.ts';

class FakeEventSource {
  static instances = [];

  constructor(url) {
    this.url = url;
    this.close = vi.fn();
    FakeEventSource.instances.push(this);
  }
}

describe('dashboard search SSE lifecycle', () => {
  beforeEach(() => {
    FakeEventSource.instances = [];
    globalThis.EventSource = FakeEventSource;
    document.body.innerHTML = '<section id="search-progress-panel" class="hidden"></section>';
  });

  afterEach(() => {
    closeSearchProgress();
    vi.unstubAllGlobals();
  });

  const emit = (source, payload) => source.onmessage({ data: JSON.stringify(payload) });
  const panelHidden = () => document.querySelector('#search-progress-panel').classList.contains('hidden');

  it('does not let a finished search timer close a newer search', () => {
    vi.useFakeTimers();
    startSearchProgress(12, 'First');
    emit(FakeEventSource.instances[0], { phase: 'complete' });
    startSearchProgress(34, 'Second');

    vi.advanceTimersByTime(5000);

    expect(FakeEventSource.instances[1].close).not.toHaveBeenCalled();
    expect(panelHidden()).toBe(false);
    vi.useRealTimers();
  });

  it('runs queued searches in order and continues after an error', () => {
    const failed = vi.fn();
    const completed = vi.fn();
    startTvSearchProgress('/a', 'A', vi.fn(), failed, null, { key: 'a' });
    startTvSearchProgress('/b', 'B', completed, vi.fn(), null, { key: 'b' });
    startTvSearchProgress('/c', 'C', vi.fn(), vi.fn(), null, { key: 'c' });
    expect(startTvSearchProgress('/b', 'B', vi.fn(), vi.fn(), null, { key: 'b' })).toBe(false);
    expect(FakeEventSource.instances.map((es) => es.url)).toEqual(['/a']);
    expect(getSearchState('b').state).toBe('queued');

    FakeEventSource.instances[0].onerror();
    expect(failed).toHaveBeenCalledOnce();
    expect(getSearchState('a').state).toBe('failed');
    expect(getSearchState('b').state).toBe('running');

    emit(FakeEventSource.instances[1], { phase: 'complete' });
    expect(completed).toHaveBeenCalledOnce();
    expect(getSearchState('b')).toBeNull();
    expect(FakeEventSource.instances.map((es) => es.url)).toEqual(['/a', '/b', '/c']);
  });

  it('tells every running and queued search that it was cancelled', () => {
    const first = vi.fn();
    const second = vi.fn();
    startTvSearchProgress('/a', 'A', vi.fn(), first, null, { key: 'a' });
    startTvSearchProgress('/b', 'B', vi.fn(), second, null, { key: 'b' });

    closeSearchProgress();

    expect(first).toHaveBeenCalledWith(expect.objectContaining({ phase: 'cancelled' }));
    expect(second).toHaveBeenCalledWith(expect.objectContaining({ phase: 'cancelled' }));
    expect(getSearchState('b')).toBeNull();
    expect(FakeEventSource.instances).toHaveLength(1);
  });
});
