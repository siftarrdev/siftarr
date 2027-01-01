import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  approveRelease,
  captureDetailsAccordionState,
  inlineStagedAction,
  restoreDetailsAccordionState,
} from '../../frontend-src/dashboard/releases.ts';
import { dashboardState } from '../../frontend-src/dashboard/core/state.ts';

const row = () => document.getElementById('episode-details-1-1-2');

// Same shape as the details modal: a refresh rebuilds the episode row open by
// default, then restores the state captured from the rows on screen.
function renderDetails() {
  document.getElementById('request-details-releases').innerHTML =
    '<details id="episode-details-1-1-2" open><summary>S01E02</summary>' +
    '<button data-stage-url="/requests/1/releases/2/use" data-stage-fields="{}"></button></details>';
}

describe('downloading from an episode row', () => {
  beforeEach(() => {
    document.body.innerHTML = '<div id="request-details-releases"></div>';
    renderDetails();
    dashboardState.currentRequestId = 1;
    window.showToast = vi.fn();
    window.refreshStagedTabData = vi.fn();
    window.reloadOpenDetailsIfActive = vi.fn(async () => {
      const state = captureDetailsAccordionState();
      renderDetails();
      restoreDetailsAccordionState(state);
    });
  });

  const downloads = [
    ['a search result', (button) => approveRelease(button)],
    ['a staged release', (button) => inlineStagedAction('/staged/5/approve', button)],
  ];

  it.each(downloads)('collapses the row after downloading %s', async (_name, download) => {
    global.fetch = vi.fn().mockResolvedValue(new Response('{}', { status: 200 }));

    await download(row().querySelector('button'));

    expect(window.reloadOpenDetailsIfActive).toHaveBeenCalled();
    expect(row().open).toBe(false);
  });

  it.each(downloads)('keeps the row open to retry when downloading %s fails', async (_name, download) => {
    global.fetch = vi.fn().mockResolvedValue(new Response('{}', { status: 500 }));

    await download(row().querySelector('button'));

    expect(row().open).toBe(true);
  });
});
