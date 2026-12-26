import { test, expect } from '@playwright/test';
import { signIn } from './journeys';
const base = '/web/challenges/challenge-page/4/leaderboard';
test('a member can change ranking metrics, inspect uncertainty and preserve rank while sorting', async ({
  page,
}) => {
  await signIn(page, 'participant_1', base);
  await expect(page.getByRole('button', { name: 'Include private entries' })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'CSV' })).toHaveCount(0);
  const combo = (name: string) => page.getByRole('combobox', { name, exact: true });
  await combo('Data split').selectOption({ label: 'Residential' });
  await combo('Rank by').selectOption('error rate');
  await expect(page).toHaveURL(/\/error%20rate$/);
  await page.reload();
  await expect(combo('Rank by')).toHaveValue('error rate');
  await expect(page.locator('tbody tr').first()).toContainText(/\d+\.\d{3} ± \d+\.\d{3}/);
  await page.getByRole('button', { name: 'Sort by team' }).click();
  await page.getByRole('searchbox', { name: 'Search teams' }).fill('Northstar');
  const row = page.locator('tbody tr').first();
  await expect(row).toContainText('Your team');
  await row.getByRole('button', { name: 'View details' }).click();
  await expect(page.getByRole('dialog')).toContainText('Provided data, Synthetic data');
  await page.getByRole('button', { name: 'Close dialog' }).click();
  await row.getByRole('button', { name: /Highlight rank/ }).click();
  await expect(row).toHaveClass(/highlight/);
  await page.goBack();
  await expect(combo('Rank by')).toHaveValue('score');
});
test('the host can toggle private rankings and guests can use the featured split link', async ({
  page,
}) => {
  await signIn(page, 'host', base);
  const toggle = page.getByRole('button', { name: 'Include private entries' });
  await toggle.click();
  await expect(toggle).toHaveAttribute('aria-pressed', 'true');
  await page.getByRole('button', { name: 'Refresh leaderboard' }).click();
  await page.goto('/auth/logout');
  await expect(page).toHaveURL(/\/$/);
  await page.goto('/featured-challenges/4/leaderboard');
  await page.getByRole('combobox', { name: 'Data split' }).selectOption({ label: 'Residential' });
  await page.reload();
  await expect(
    page.getByRole('combobox', { name: 'Data split' }).locator('option:checked'),
  ).toHaveText('Residential');
  await expect(toggle).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'View details' }).first()).toBeVisible();
});
