import { test, expect } from '@playwright/test';
import { signIn } from './journeys';

test('dashboard and draft setup use the same layout on a cold visit as after opening a challenge', async ({
  page,
}) => {
  await signIn(page, 'host', '/web/dashboard');
  const layout = page.locator('.challenge-layout');
  for (const path of ['/web/dashboard', '/web/challenge-create']) {
    await page.goto(path);
    await expect(layout).toHaveCSS('display', 'grid');
    const twoColumns = await layout.evaluate((node) => getComputedStyle(node).gridTemplateColumns);
    expect(twoColumns.split(' ')).toHaveLength(2);
    await page.goto('/web/challenges/challenge-page/4/overview');
    await expect(
      page.getByRole('heading', { name: 'Urban Scene Parsing', exact: true }),
    ).toBeVisible();
    await page.getByRole('link', { name: 'Dashboard', exact: true }).first().click();
    await expect(page.locator('.dashboard .symbol')).toHaveCSS('width', '46px');
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(layout).toHaveCSS('grid-template-columns', /^[\d.]+px$/);
    await page.setViewportSize({ width: 1440, height: 960 });
  }
});

test('phase bars and totals open the exact submission groups, including empty in-progress lists', async ({
  page,
}) => {
  await signIn(page, 'host', '/web/host-analytics?challenge=4');
  const phase = page.getByRole('article', { name: 'Development activity' });
  await expect(phase).toBeVisible();
  await expect(page.locator('.analytics-totals > div')).toHaveCount(6);
  await expect(page.locator('.analytics-totals')).toContainText('Finished');
  for (const [key, label] of [
    ['finished', 'finished'],
    ['failed', 'failed'],
    ['in_progress', 'in progress'],
    ['other', 'other'],
  ]) {
    const link = phase.getByRole('link', {
      name: new RegExp('^' + label + ' [0-9,]+ for Development$', 'i'),
    });
    const count = Number((await link.locator('b').innerText()).replaceAll(',', ''));
    if (key === 'finished' || key === 'failed') expect(count).toBeGreaterThan(0);
    await link.click();
    await expect(page.getByLabel('Filter by status')).toHaveValue(key);
    await expect(
      page.getByRole('combobox', { name: 'Phase', exact: true }).locator('option:checked'),
    ).toHaveText('Development');
    if (count === 0) await expect(page.getByText('No matching submissions')).toBeVisible();
    else {
      await expect(page.locator('tbody tr')).toHaveCount(count);
      if (key === 'finished' || key === 'failed')
        await expect(page.locator('tbody tr').first()).toContainText(key);
    }
    await page.goBack();
    await expect(phase).toBeVisible();
  }
});
