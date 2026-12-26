/** Tie a successful QA run to its actual input files, including local changes. */
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { readFileSync, existsSync, mkdirSync, renameSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';

const root = resolve('..');
const reference = [
  'apps',
  'evalai',
  'settings',
  'scripts/seed.py',
  'scripts/monitoring/evalai_interface.py',
  'scripts/workers',
  'scripts/lambda',
  'examples',
  'tests',
  'manage.py',
  '.dockerignore',
  'pyproject.toml',
  'frontend/src/views/web',
  'frontend/src/js',
  'frontend/src/images',
  'frontend/tests',
  'docker/prod',
  'docker/dev',
];
const migrated = ['webapp'];
const invoke = (...args) =>
  execFileSync('git', args, { cwd: root, encoding: 'utf8', maxBuffer: 8 * 1024 * 1024 });

function snapshot(paths) {
  const list = invoke(
    'ls-files',
    '-z',
    '--cached',
    '--others',
    '--exclude-standard',
    '--',
    ...paths,
  )
    .split('\0')
    .filter((s) => s && !s.endsWith('.md'))
    .sort();
  const entries = {};
  const digest = createHash('sha256');
  for (const name of list) {
    const path = resolve(root, name);
    if (!existsSync(path)) continue;
    entries[name] = createHash('sha256').update(readFileSync(path)).digest('hex');
    digest.update(name + '\0' + entries[name] + '\n');
  }
  assert(Object.keys(entries).length > 50);
  return { sha256: digest.digest('hex'), entries };
}

const start = process.argv[2] === 'start';
const end = process.argv[2] === 'finish';
assert(start || end, 'Use start before the build or finish after every test passes.');
const project = process.env.COMPOSE_PROJECT_NAME;
assert(project && /^evalai-next-qa(?:-[0-9a-f]{16})?$/.test(project));
const files = '.local/' + project + '.inputs.json';
mkdirSync('.local', { recursive: true, mode: 0o700 });
const current = {
  revision: invoke('rev-parse', 'HEAD').trim(),
  source: snapshot(reference),
  migration: snapshot(migrated),
};
if (start) {
  writeFileSync(files, JSON.stringify({ ...current, started: new Date().toISOString() }), {
    mode: 0o600,
  });
  console.log('Recorded EvalAI inputs for the build at ' + current.revision.slice(0, 10));
} else {
  const before = JSON.parse(readFileSync(files, 'utf8'));
  for (const scope of ['source', 'migration']) {
    if (current[scope].sha256 !== before[scope].sha256) {
      const previous = before[scope].entries;
      const next = current[scope].entries;
      const changed = [...new Set([...Object.keys(previous), ...Object.keys(next)])].filter(
        (k) => previous[k] !== next[k],
      );
      throw Error(
        'Inputs changed during verification. Rebuild and rerun after checking ' +
          changed.slice(0, 12).join(', '),
      );
    }
  }
  const report = {
    started: before.started,
    completed: new Date().toISOString(),
    revision: before.revision,
    cleanInstall: project !== 'evalai-next-qa',
    checks: [
      'TypeScript, ESLint, formatting, Vitest and production build',
      'Django checks, migrations and browser API tests',
      'Original API regression tests with the documented compatibility adapters and exclusions',
      'Chrome journeys, responsive checks and screenshot gallery',
      'Isolated HTTPS deployment checks',
    ],
    source: { files: Object.keys(current.source.entries).length, sha256: current.source.sha256 },
    migration: {
      files: Object.keys(current.migration.entries).length,
      sha256: current.migration.sha256,
    },
  };
  writeFileSync(files, JSON.stringify(report, null, 2) + '\n', { mode: 0o600 });
  renameSync(files, '.local/verification.json');
  console.log('Verified matching source files from build to completed tests.');
}
