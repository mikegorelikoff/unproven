'use strict';

const dialog = document.querySelector('#install');
const promptBox = document.querySelector('#prompt');
const copy = document.querySelector('#copy');
const message = document.querySelector('#message');
const initialMessage = message.textContent;
const initialButton = copy.firstChild.textContent;

function syncDialog() {
  const active = new URL(location.href).searchParams.has('install');
  if (active && !dialog.open) {
    copy.firstChild.textContent = initialButton;
    message.textContent = initialMessage;
    dialog.showModal();
  } else if (!active && dialog.open) {
    dialog.close();
  }
}

for (const link of document.querySelectorAll('[data-install]')) {
  link.addEventListener('click', event => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    const url = new URL(location.href);
    url.searchParams.set('install', '1');
    history.pushState({ install: true }, '', url);
    syncDialog();
  });
}

window.addEventListener('popstate', syncDialog);
dialog.addEventListener('close', () => {
  const url = new URL(location.href);
  if (!url.searchParams.has('install')) return;
  if (history.state?.install) {
    history.back();
  } else {
    url.searchParams.delete('install');
    history.replaceState(null, '', url);
  }
});
dialog.addEventListener('click', event => {
  if (event.target !== dialog) return;
  const r = dialog.getBoundingClientRect();
  if (event.clientX < r.left || event.clientX > r.right ||
      event.clientY < r.top || event.clientY > r.bottom) dialog.close();
});
copy.addEventListener('click', async () => {
  try {
    await navigator.clipboard.writeText(promptBox.value);
    copy.firstChild.textContent = 'Copied ';
    message.textContent = 'Paste the prompt into your agent in the project you want to check.';
  } catch {
    promptBox.focus();
    promptBox.select();
    message.textContent = 'Prompt selected. Copy it with ⌘C or Ctrl+C.';
  }
});
syncDialog();

const steps = [
  ['==', '6', 'repair', 'Day 0 returns 6. The customer loses a day.'],
  ['==', '7', 'observed', 'Day 0 returns 7. The corrected body meets the original rule within the stated bounds.'],
  ['>=', '7', 'stale', '“At least seven” also allows eight. The rule changed, so the original check needs review.']
];
const buttons = document.querySelectorAll('[data-step]');
for (const button of buttons) {
  button.addEventListener('click', () => {
    for (const other of buttons) other.setAttribute('aria-pressed', String(other === button));
    const step = steps[Number(button.dataset.step)];
    ['rule', 'days', 'verdict', 'reason'].forEach((id, i) => {
      document.getElementById(id).textContent = step[i];
    });
  });
}
