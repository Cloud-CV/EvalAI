import { execFileSync } from 'node:child_process';
import type { Page } from '@playwright/test';

// Test-only reader for the isolated file mail backend. Never expose an inbox over HTTP.
export function mailPath(address: string, prefix: string) {
  if (!/^[a-z0-9-]+@example\.test$/.test(address))
    throw Error('Use a unique local test recipient.');
  const url = execFileSync(
    'docker',
    [
      'compose',
      '-f',
      'local/compose.yaml',
      'exec',
      '-T',
      'django',
      'python',
      'webapp/local/outbox.py',
      address,
      prefix,
    ],
    { encoding: 'utf-8' },
  ).trim();
  const result = new URL(url).pathname;
  if (!result || !result.startsWith(prefix)) throw Error('Expected a matching local email.');
  return result;
}
export async function openMail(page: Page, email: string, prefix: string) {
  const path = mailPath(email, prefix);
  await page.goto(path);
}
