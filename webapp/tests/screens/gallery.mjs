/** Generate a local, read-only index of actual QA screenshots. Never collect account data. */
import assert from 'node:assert/strict';
import { access, readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';

const folder = '.local/screens';
const site = 'http://127.0.0.1:5173';
const roles = {
  visitor: 'Visitor',
  explorer: 'New participant',
  participant_1: 'Team member',
  review_pending: 'Awaiting approval',
  participant_4: 'Submitter',
  host: 'Host',
};
const labels = {
  '': 'Landing page',
  login: 'Sign in',
  signup: 'Create an account',
  'reset-password': 'Reset password',
  contact: 'Contact EvalAI',
  about: 'About EvalAI',
  team: 'People behind EvalAI',
  'privacy-policy': 'Privacy policy',
  'get-involved': 'Get involved',
  list: 'Browse challenges',
  'invalid-path': 'Page not found',
  overview: 'Challenge overview',
  phases: 'Phases',
  participate: 'Participate',
  evaluation: 'Evaluation',
  leaderboard: 'Leaderboard',
  migration: 'Migration overview',
  models: 'Model fields',
  staff: 'Staff tools',
  templates: 'Original templates',
  messages: 'Email templates',
  features: 'Added features',
  dashboard: 'Dashboard',
  teams: 'Participant teams',
  'challenge-host-teams': 'Host teams',
  'host-analytics': 'Host analytics',
  'hosted-challenges': 'Hosted challenges',
  'challenge-create': 'Create a challenge',
  'permission-denied': 'Permission denied',
  'update-profile': 'Edit profile',
  'auth-token': 'API token',
  'change-password': 'Change password',
  'deactivate-account': 'Deactivate account',
  prizes: 'Prizes',
  sponsors: 'Sponsors',
  discussions: 'Discussions',
  submission: 'Submit predictions',
  'my-submission': 'My submissions',
  'my-challenge-all-submission': 'Review submissions',
  approval_team: 'Team approvals',
  manage: 'Challenge settings',
};
const tools = {
  runs: 'Rerun a phase',
  final: 'Final evaluation',
  rehearsal: 'Launch rehearsal',
  announcements: 'Announcements',
  workers: 'Workers and logs',
  access: 'Participation rules',
  phases: 'Phase settings',
  submission: 'Submission settings',
  evaluation: 'Evaluation settings',
  leaderboard: 'Leaderboard settings',
  content: 'Challenge content',
  activity: 'Change history',
};
function title(url, account) {
  const params = url.searchParams;
  if (params.get('method') === 'cli') return 'Command line submission';
  const feature = params.get('tool') || params.get('panel');
  if (feature) return tools[feature];
  const last = params.get('section') || url.pathname.split('/').at(-1);
  if (last === 'participate')
    return url.pathname.includes('/1/') ? 'Open registration' : 'Closed registration';
  if (account === 'review_pending') return 'Waiting for host approval';
  return labels[last];
}
function escape(text) {
  return text
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;');
}
const cards = [];
const filters = [];
for (const [account, role] of Object.entries(roles)) {
  const entries = JSON.parse(await readFile(join(folder, account, 'checks.json'), 'utf8'));
  const seen = new Set();
  filters.push(
    `<button type="button" data-role="${account}" aria-pressed="false">${role} <span>${entries.length}</span></button>`,
  );
  for (const { path, slug, sizes } of entries) {
    assert.match(slug, /^[a-z0-9-]+$/i);
    assert(!seen.has(slug));
    seen.add(slug);
    const url = new URL(path.replace('/SPLIT', ''), site);
    assert.equal(url.origin, site);
    const name = title(url, account);
    assert(name, path);
    const src = `${account}/${slug}`;
    for (const width of [1440, 820, 390, 320]) {
      const size = sizes.find((item) => item.width === width);
      assert(size && size.overflow <= 1);
      if (width === 1440 || width === 390) {
        assert.deepEqual(size.axe, []);
        await access(join(folder, src + '-' + width + '.png'));
      }
    }
    cards.push(`<article data-account="${account}" data-file="${src}" data-live="${escape(url.href)}">
   <button class="preview" type="button">
    <span class="photo"><img src="${src}-1440.png" loading="lazy" alt=""></span>
    <span class="text"><span class="role">${role}</span><strong>${escape(name)}</strong></span>
   </button>
  </article>`);
  }
}
const html = await readFile('tests/screens/gallery.html', 'utf8');
await writeFile(
  join(folder, 'index.html'),
  html
    .replaceAll('{site}', site)
    .replaceAll('{total}', String(cards.length))
    .replaceAll('{shots}', String(cards.length * 2))
    .replace('{cards}', cards.join('\n'))
    .replace('{roles}', filters.join('\n')),
);
console.log('Saved ' + cards.length * 2 + ' images in .local/screens/index.html');
