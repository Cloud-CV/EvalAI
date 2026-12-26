import { expect, test } from '@playwright/test';
import { exampleSplit } from './journeys';
import { readFile } from 'node:fs/promises';

test('the coverage page links to local screens and exports the source inventory', async ({
  page,
}) => {
  await page.goto('/');
  await page.getByRole('button', { name: 'Decline', exact: true }).click();
  await page.getByRole('link', { name: 'Feature coverage', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Feature coverage', level: 1 })).toBeVisible();
  const search = page.getByRole('searchbox', { name: 'Search features' });
  await search.fill('R32');
  const split = await exampleSplit(page);
  await expect(page.getByRole('link', { name: 'Open Metric leaderboard' })).toHaveAttribute(
    'href',
    '/web/challenges/challenge-page/4/leaderboard/' + split + '/error%20rate',
  );
  await search.fill('R25');
  await expect(page.getByText('All submissions', { exact: true })).toBeVisible();
  await expect(page.getByRole('link', { name: 'Open All submissions' })).toHaveAttribute(
    'href',
    /my-challenge-all-submission/,
  );
  await search.fill('D16');
  await expect(page.getByText('Open or close registration', { exact: true })).toBeVisible();
  await search.fill('Launch rehearsal');
  await expect(page.getByRole('link', { name: 'Open Launch rehearsal' })).toHaveAttribute(
    'href',
    /tool=rehearsal/,
  );
  await search.fill('');
  await page.getByRole('button', { name: /Model fields/ }).click();
  await search.fill('is_restricted_to_select_one_submission');
  await expect(
    page.getByText('is_restricted_to_select_one_submission', { exact: true }),
  ).toBeVisible();
  const download = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Download inventory' }).click();
  const body = JSON.parse(await readFile(await (await download).path(), 'utf8'));
  for (const [k, n] of Object.entries({
    routes: 56,
    dialogs: 27,
    features: 6,
    staff: 27,
    models: 332,
    templates: 83,
    messages: 32,
  })) {
    expect(body[k]).toHaveLength(n);
  }
  await page.setViewportSize({ width: 320, height: 720 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
});
