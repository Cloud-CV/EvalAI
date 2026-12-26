'use strict';
const el = (selector) => document.querySelector(selector);
const screens = [...document.querySelectorAll('article')];
const types = document.querySelectorAll('button[data-role]');
const sizes = document.querySelectorAll('button[data-width]');
const modal = el('dialog');
let active;
let width = 1440;
let role = 'all';
function filter() {
  const word = el('input').value.trim().toLowerCase();
  let total = 0;
  for (const screen of screens) {
    const include =
      (role === 'all' || screen.dataset.account === role) &&
      screen.textContent.toLowerCase().includes(word);
    screen.hidden = !include;
    if (include) total++;
  }
  el('#result').textContent = total
    ? total + (total === 1 ? ' screen' : ' screens')
    : 'No screens found. Try a different role or search.';
}
function source(screen) {
  return screen.dataset.file + '-' + width + '.png';
}
function show(screen) {
  active = screen;
  el('#title').textContent =
    screen.querySelector('strong').textContent + ' · ' + screen.querySelector('.role').textContent;
  el('#viewer').classList.toggle('phone', width === 390);
  el('#viewer').scrollTop = 0;
  el('#capture').src = source(screen);
  el('#capture').alt = el('#title').textContent;
  el('#image').href = source(screen);
  el('#switch').textContent = width === 390 ? 'Desktop' : 'Phone';
  el('#live').href = screen.dataset.live;
  if (!modal.open) modal.showModal();
}
function resize(next) {
  width = next;
  el('#grid').classList.toggle('phone', width === 390);
  for (const button of sizes)
    button.setAttribute('aria-pressed', String(Number(button.dataset.width) === width));
  for (const screen of screens) screen.querySelector('img').src = source(screen);
  if (modal.open) show(active);
}
function move(delta) {
  const shown = screens.filter((s) => !s.hidden);
  if (shown.length) show(shown[(shown.indexOf(active) + delta + shown.length) % shown.length]);
}
for (const button of types)
  button.addEventListener('click', () => {
    role = button.dataset.role;
    for (const b of types) b.setAttribute('aria-pressed', String(button === b));
    filter();
  });
for (const screen of screens)
  screen.querySelector('button').addEventListener('click', () => show(screen));
for (const button of sizes)
  button.addEventListener('click', () => resize(Number(button.dataset.width)));
el('input').addEventListener('input', filter);
el('#close').addEventListener('click', () => modal.close());
el('#switch').addEventListener('click', () => resize(width === 390 ? 1440 : 390));
el('#back').addEventListener('click', () => move(-1));
el('#next').addEventListener('click', () => move(1));
modal.addEventListener('keydown', (event) => {
  if (event.key === 'ArrowLeft') move(-1);
  if (event.key === 'ArrowRight') move(1);
});
filter();
