import { expect, test } from '@playwright/test';
import { signIn } from './journeys';
test('a host can open the dashboard, inspect challenge analytics and download participants', async ({
  page,
}) => {
  await signIn(page, 'host', '/web/dashboard');
  await expect(page.locator('a.recent')).toHaveCount(3);
  await page.getByRole('link', { name: 'Host analytics', exact: true }).click();
  await page
    .getByRole('combobox', { name: 'Challenge', exact: true })
    .selectOption({ label: 'Urban Scene Parsing' });
  await expect(page.getByRole('table').getByText('Development', { exact: true })).toBeVisible();
  const file = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Download participants' }).click();
  expect((await file).suggestedFilename()).toBe('participants-4.csv');
  await page.getByRole('link', { name: 'Hosted challenges', exact: true }).click();
  await expect(page.locator('article').filter({ hasText: 'Urban Scene Parsing' })).toBeVisible();
});
