import { test, expect } from '@playwright/test';
import { signIn } from './journeys';

const base = '/web/challenges/challenge-page/4';
test('closed registration is explicit for explorers and keeps the public leaderboard accessible', async ({
  page,
}) => {
  await signIn(page, 'explorer', base + '/participate');
  await expect(page.getByRole('heading', { name: 'Registration is closed' })).toBeVisible();
  await expect(page.getByRole('link', { name: 'Participate Closed' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Join challenge' })).toHaveCount(0);
  await page.getByRole('link', { name: 'View leaderboard' }).click();
  await expect(page.locator('tbody tr').first()).toBeVisible();
  await expect(page.getByRole('link', { name: 'Manage', exact: true })).toHaveCount(0);
});
