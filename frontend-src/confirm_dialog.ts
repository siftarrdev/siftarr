// The in-app replacement for window.confirm().
//
// Loaded as a classic script in <head>, so `siftarrConfirm` and the
// `data-confirm` handler exist before any button can be clicked.
//
// Markup: put data-confirm="question" on a <form> or a submit button, with
// optional data-confirm-title and data-confirm-label.
interface ConfirmOptions {
  message: string;
  title?: string;
  confirmLabel?: string;
}

// Merges with the DOM's Window type.
// eslint-disable-next-line @typescript-eslint/no-unused-vars
interface Window {
  siftarrConfirm: (options: ConfirmOptions) => Promise<boolean>;
}

(() => {
  // One dialog at a time; a second request waits for the first answer.
  let queue: Promise<unknown> = Promise.resolve();

  function show({ message, title = 'Please confirm', confirmLabel = 'Confirm' }: ConfirmOptions): Promise<boolean> {
    const dialog = document.createElement('dialog');
    dialog.setAttribute('aria-labelledby', 'confirm-dialog-title');
    dialog.setAttribute('aria-describedby', 'confirm-dialog-message');
    dialog.className =
      'm-auto w-[calc(100%-2rem)] max-w-lg rounded-2xl border border-gray-700/60 bg-surface-900 p-6 text-gray-200 shadow-2xl backdrop:bg-black/60 backdrop:backdrop-blur-sm';
    dialog.innerHTML =
      '<h2 id="confirm-dialog-title" class="text-lg font-semibold text-white"></h2>' +
      '<p id="confirm-dialog-message" class="mt-2 max-h-[50vh] overflow-y-auto whitespace-pre-line text-sm text-gray-400 overflow-wrap-anywhere"></p>' +
      '<div class="mt-6 flex flex-wrap justify-end gap-3">' +
      '<button type="button" data-confirm-cancel class="btn-ghost" autofocus>Cancel</button>' +
      '<button type="button" data-confirm-accept class="btn-danger"></button>' +
      '</div>';
    const part = (selector: string) => dialog.querySelector(selector) as HTMLElement;
    const heading = part('h2');
    const body = part('p');
    const cancel = part('[data-confirm-cancel]');
    const accept = part('[data-confirm-accept]');
    heading.textContent = title;
    body.textContent = message;
    accept.textContent = confirmLabel;

    const opener = document.activeElement as HTMLElement | null;
    return new Promise((resolve) => {
      const finish = (confirmed: boolean) => {
        if (!dialog.isConnected) return;
        dialog.close();
        dialog.remove();
        opener?.focus();
        resolve(confirmed);
      };
      cancel.addEventListener('click', () => finish(false));
      accept.addEventListener('click', () => finish(true));
      // Escape.
      dialog.addEventListener('cancel', (event) => {
        event.preventDefault();
        finish(false);
      });
      // A click on the dialog element itself, outside its content box, is the backdrop.
      dialog.addEventListener('click', (event) => {
        if (event.target !== dialog) return;
        const box = dialog.getBoundingClientRect();
        const inside =
          event.clientX >= box.left &&
          event.clientX <= box.right &&
          event.clientY >= box.top &&
          event.clientY <= box.bottom;
        if (!inside) finish(false);
      });
      // Keep page shortcuts (Escape, arrows, focus traps) away from what is behind.
      dialog.addEventListener('keydown', (event) => event.stopPropagation());
      document.body.appendChild(dialog);
      dialog.showModal();
      cancel.focus();
    });
  }

  function siftarrConfirm(options: ConfirmOptions): Promise<boolean> {
    const answer = queue.then(() => show(options));
    queue = answer;
    return answer;
  }

  const confirmedForms = new WeakSet<HTMLFormElement>();

  document.addEventListener(
    'submit',
    (event) => {
      const form = event.target as HTMLFormElement;
      const submitter = (event as SubmitEvent).submitter;
      const source = submitter?.dataset.confirm ? submitter : form;
      const message = source.dataset.confirm;
      if (!message || confirmedForms.delete(form)) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      void siftarrConfirm({
        message,
        title: source.dataset.confirmTitle,
        confirmLabel: source.dataset.confirmLabel,
      }).then((confirmed) => {
        if (!confirmed) return;
        confirmedForms.add(form);
        form.requestSubmit(submitter);
      });
    },
    true,
  );

  window.siftarrConfirm = siftarrConfirm;
})();
