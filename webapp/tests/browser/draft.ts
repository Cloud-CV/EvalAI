import { execFileSync } from 'node:child_process';

/** Make a disposable private challenge in the local database. Real ones come from GitHub. */
export function makeDraft(title: string, evaluator: 'binary' | 'lines' = 'binary') {
  const id = execFileSync(
    'docker',
    [
      'compose',
      '-f',
      'local/compose.yaml',
      'exec',
      '-T',
      'django',
      'python',
      'webapp/local/draft.py',
      title,
      evaluator,
    ],
    { encoding: 'utf-8' },
  ).trim();
  if (!/^\d+$/.test(id) || Number(id) <= 10) throw Error('Expected a fresh QA draft.');
  return id;
}
