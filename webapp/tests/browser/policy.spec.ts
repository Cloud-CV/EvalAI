import { test, expect } from '@playwright/test';
import { signIn } from './journeys';
import { policyFailures } from './policy';

test('public and authenticated routes respect the browser script policy', async ({ page }) => {
  const failures = await policyFailures(page);
  const response = await page.goto('/');
  const header = response?.headers()['content-security-policy'] ?? '';
  const scripts = header
    .split(';')
    .map((s) => s.trim())
    .find((s) => s.startsWith('script-src '));
  expect(scripts).toContain("'self'");
  expect(scripts).not.toMatch(/'unsafe-(?:eval|inline)'/);
  await expect(page.getByRole('heading', { name: /Benchmark AI/ })).toBeVisible();
  await signIn(page, 'host', '/web/host-analytics?challenge=4');
  await expect(page.getByRole('article', { name: 'Development activity' })).toBeVisible();
  await page.reload();
  await expect(page.getByRole('article', { name: 'Final activity' })).toBeVisible();
  expect(failures).toEqual([]);
});
