import { signInStaff } from './staff';
import { expect, test } from '@playwright/test';

test('local staff can sign in through the proxy, open the original admin views, and sign out', async ({
  page,
}) => {
  const base = await signInStaff(page);
  for (const [path, title] of [
    ['challenges/challenge/', 'Select challenge to change'],
    ['challenges/challenge/4/change/', 'Change challenge'],
    ['jobs/submission/', 'Select submission to change'],
    ['participants/participantteam/', 'Select participant team to change'],
  ]) {
    await page.goto(base + '/api/admin/' + path);
    await expect(page.getByRole('heading', { name: title, exact: true })).toBeVisible();
  }
  await page.locator('#logout-form button').click();
  await expect(page).toHaveURL(base + '/api/admin/logout/');
  await page.goto(base + '/api/admin/');
  await expect(page).toHaveURL(/\/api\/admin\/login\//);
});
