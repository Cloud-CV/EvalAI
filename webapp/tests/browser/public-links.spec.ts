import { expect, test } from '@playwright/test';

import { exampleSplit } from './journeys';
const base = '/web/challenges/challenge-page/4';
test('original public challenge URLs show public data and only private actions request sign-in', async ({
  page,
}) => {
  await page.goto(base);
  await page.getByRole('button', { name: 'Decline', exact: true }).click();
  await expect(
    page.getByRole('heading', { name: 'Urban Scene Parsing', exact: true }),
  ).toBeVisible();
  await expect(page).toHaveTitle(/Urban Scene Parsing/);
  await expect(page.getByRole('link', { name: 'Manage', exact: true })).toHaveCount(0);
  for (const path of [
    'evaluation',
    'phases',
    'participate',
    'prizes',
    'sponsors',
    'leaderboard/' + (await exampleSplit(page)) + '/error%20rate',
  ]) {
    await page.goto(base + '/' + path);
    await expect(page.locator('h1')).toHaveText('Urban Scene Parsing');
    await expect(page).toHaveURL(new RegExp(path + '$'));
    await expect(page.getByRole('heading', { name: 'This tab is unavailable' })).toHaveCount(0);
  }
  await expect(page.getByRole('combobox', { name: 'Rank by' })).toHaveValue('error rate');
  await expect(page.getByRole('button', { name: 'Include private entries' })).toHaveCount(0);
  await page.goto(base + '/submission');
  await expect(page).toHaveURL(/auth\/login\?next=.*submission/);
});
test('direct visits and browser navigation announce the resolved view', async ({ page }) => {
  await page.goto('/web/challenges/list');
  await page.getByRole('button', { name: 'Decline', exact: true }).click();
  await expect(page).toHaveTitle('Challenges · EvalAI');
  await page.getByRole('link', { name: 'Urban Scene Parsing', exact: true }).click();
  await expect(page).toHaveTitle(/Urban Scene Parsing · EvalAI/);
  await page.goBack();
  await expect(page).toHaveTitle('Challenges · EvalAI');
});
