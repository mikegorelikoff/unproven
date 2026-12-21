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
  ['==', '6', 'Rule saved', 'The agent records “exactly seven days” before editing the code. A request on day 0 is due on day 7.'],
  ['==', '6', 'Bug found · repair', 'Starting on day 0, the code returns 6 instead of 7. The customer loses a day.'],
  ['==', '7', 'Fix checked · observed', 'The agent changes 6 to 7 and checks the same rule. The corrected body meets it within the stated range.'],
  ['>=', '7', 'Rule changed · stale', 'What if someone changes “exactly” to “at least”? Day 8 would now qualify. Unproven flags the change for review.']
];
const example = document.querySelector('#example');
const simulation = document.querySelector('#simulation');
const bar = document.querySelector('.progress div');
const play = document.querySelector('#play');
const buttons = [...document.querySelectorAll('[data-step]')];
const motion = matchMedia('(prefers-reduced-motion: reduce)');
const query = new URLSearchParams(location.search);
const stepDuration = 5000;
let stage = 0;
let elapsed = 0;
let started = 0;
let frame = null;
let finished = false;

function render(index) {
  stage = index;
  simulation.dataset.stage = String(index);
  for (const [i, button] of buttons.entries()) {
    button.setAttribute('aria-pressed', String(i === stage));
  }
  ['rule', 'days', 'verdict', 'reason'].forEach((id, i) => {
    document.getElementById(id).textContent = steps[stage][i];
  });
}
function refresh() {
  const pos = Math.min(elapsed / stepDuration, steps.length);
  const next = Math.min(Math.floor(pos), steps.length - 1);
  if (next !== stage) render(next);
  bar.style.transform = 'scaleX(' + (pos / steps.length) + ')';
  const label = frame !== null ? 'Pause' : finished ? 'Replay' : elapsed ? 'Resume' : 'Play demo';
  if (play.textContent !== label) play.textContent = label;
}
function pause() {
  if (frame === null) return;
  cancelAnimationFrame(frame);
  frame = null;
  refresh();
}
function tick(now) {
  elapsed = Math.max(0, now - started);
  if (elapsed >= steps.length * stepDuration) {
    finished = true;
    frame = null;
  } else {
    frame = requestAnimationFrame(tick);
  }
  refresh();
}
function start() {
  if (frame !== null) return;
  if (finished) elapsed = 0;
  finished = false;
  started = performance.now() - elapsed;
  frame = requestAnimationFrame(tick);
  refresh();
}
play.addEventListener('click', () => frame === null ? start() : pause());
for (const [i, button] of buttons.entries()) {
  button.addEventListener('click', () => {
    pause();
    elapsed = i * stepDuration;
    finished = i === steps.length - 1;
    refresh();
  });
}
function applyMotion() {
  const reduced = motion.matches || query.get('reduce') === '1';
  document.documentElement.classList.toggle('reduced', reduced);
  if (reduced) pause();
}
applyMotion();
motion.addEventListener('change', applyMotion);
document.querySelector('.discover').addEventListener('click', event => {
  if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  pause();
  elapsed = 0;
  finished = false;
  refresh();
  if (!document.documentElement.classList.contains('reduced')) start();
});
document.addEventListener('visibilitychange', () => { if (document.hidden) pause(); });
document.querySelectorAll('[data-install]').forEach(link => link.addEventListener('click', pause));
new IntersectionObserver(entries => {
  if (!entries[0].isIntersecting && elapsed > 600) pause();
}).observe(example);

if (query.has('t')) {
  const seconds = Number(query.get('t'));
  if (Number.isFinite(seconds)) {
    elapsed = Math.max(0, Math.min(seconds * 1000, steps.length * stepDuration));
    finished = elapsed === steps.length * stepDuration;
    refresh();
  }
}
if (query.has('demo') && !query.has('t') && !dialog.open) {
  window.addEventListener('load', () => {
    example.scrollIntoView({ behavior: 'instant', block: 'center' });
    if (!document.documentElement.classList.contains('reduced')) start();
  }, { once: true });
}
window.__ready = true;
