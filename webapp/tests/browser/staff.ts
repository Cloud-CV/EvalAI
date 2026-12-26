import { execFileSync } from 'node:child_process';
import { expect, type Page } from '@playwright/test';

export async function signInStaff(page: Page) {
  const port = Number(process.env.NEXTWEB_PORT || 8012);
  if (!Number.isInteger(port) || port < 1024 || port > 65535)
    throw Error('Expected a local Django port.');
  const base = 'http://127.0.0.1:' + port;
  await page.goto(base + '/api/admin/');
  await expect(page).toHaveURL(new RegExp('^http://127\\.0\\.0\\.1:' + port + '/api/admin/login/'));
  const password = execFileSync(
    'docker',
    [
      'compose',
      '-f',
      'local/compose.yaml',
      'exec',
      '-T',
      'django',
      'cat',
      '/var/lib/nextweb/admin-password',
    ],
    { encoding: 'utf-8' },
  ).trim();
  await page.locator('[name="username"]').fill('admin');
  await page.locator('[name="password"]').fill(password);
  await page.locator('input[type="submit"]').click();
  await expect(page).toHaveURL(base + '/api/admin/');
  await expect(page.locator('#content-main tbody tr').first()).toBeVisible();
  return base;
}
