import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import '../../frontend-src/confirm_dialog.ts';

const dialog = () => document.querySelector('dialog');
const click = (selector) => dialog().querySelector(selector).click();

describe('confirm dialog', () => {
  beforeAll(() => {
    // jsdom does not implement modal dialogs.
    HTMLDialogElement.prototype.showModal = function () {
      this.open = true;
    };
    HTMLDialogElement.prototype.close = function () {
      this.open = false;
    };
  });

  beforeEach(() => {
    document.body.innerHTML = '';
  });

  it('shows dynamic text as text and resolves with the choice', async () => {
    const answer = window.siftarrConfirm({ message: '<img src=x>', confirmLabel: 'Download anyway' });
    await vi.waitFor(() => expect(dialog()).not.toBeNull());

    expect(dialog().querySelector('img')).toBeNull();
    expect(dialog().textContent).toContain('<img src=x>');
    expect(document.activeElement.textContent).toBe('Cancel');
    click('[data-confirm-accept]');

    await expect(answer).resolves.toBe(true);
    expect(dialog()).toBeNull();
  });

  it('treats Escape as cancel', async () => {
    const answer = window.siftarrConfirm({ message: 'Delete?' });
    await vi.waitFor(() => expect(dialog()).not.toBeNull());

    dialog().dispatchEvent(new Event('cancel', { cancelable: true }));

    await expect(answer).resolves.toBe(false);
  });

  it.each([
    ['form', '<form data-confirm="Delete this rule?"><button>Delete</button></form>'],
    ['submit button', '<form><button data-confirm="Replace rules?">Apply</button></form>'],
  ])('submits only after the user accepts when data-confirm is on the %s', async (_where, html) => {
    document.body.innerHTML = html;
    const submitted = vi.fn((event) => event.preventDefault());
    document.querySelector('form').addEventListener('submit', submitted);

    document.querySelector('form button').click();
    await vi.waitFor(() => expect(dialog()).not.toBeNull());
    click('[data-confirm-cancel]');
    await vi.waitFor(() => expect(dialog()).toBeNull());
    expect(submitted).not.toHaveBeenCalled();

    document.querySelector('form button').click();
    await vi.waitFor(() => expect(dialog()).not.toBeNull());
    click('[data-confirm-accept]');
    await vi.waitFor(() => expect(submitted).toHaveBeenCalledTimes(1));
  });
});
