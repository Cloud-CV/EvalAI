import { test, expect } from '@playwright/test';
test('the landing page displays the four featured Django records and searches the entire catalog', async ({
  page,
}) => {
  await page.goto('/');
  await page.getByRole('button', { name: 'Decline', exact: true }).click();
  const featured = page.getByRole('region', { name: 'Featured challenges' });
  await expect(featured.getByRole('article')).toHaveCount(4);
  await expect(featured.getByRole('heading', { name: 'Urban Scene Parsing' })).toBeVisible();
  const query = page.getByRole('combobox', { name: 'Search all challenges' });
  await query.fill('Lidar');
  await query.press('Enter');
  await expect(page).toHaveURL(/challenges\/list\?q=Lidar/);
  await expect(page.getByRole('article')).toHaveCount(1);
  await expect(page.getByRole('heading', { name: 'Lidar Scene Segmentation' })).toBeVisible();
});
test('the landing page leaves out featured challenges when there are none', async ({ page }) => {
  await page.route('**/next/catalog/featured/**', (route) =>
    route.fulfill({ json: { count: 0, next: null, previous: null, results: [] } }),
  );
  await page.goto('/contact');
  await page.getByRole('button', { name: 'Decline', exact: true }).click();
  const answer = page.waitForResponse('**/next/catalog/featured/**');
  await page
    .getByRole('banner')
    .getByRole('link', { name: /EvalAI/ })
    .first()
    .click();
  await answer;
  await expect(page.getByRole('heading', { name: 'EvalAI in numbers' })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Featured challenges' })).toHaveCount(0);
});
test('the catalog pages through every example challenge', async ({ page }) => {
  await page.goto('/web/challenges/list');
  await page.getByRole('button', { name: 'Decline', exact: true }).click();
  const pages = page.getByRole('navigation', { name: 'Challenge pages' });
  const cards = page.getByRole('main').getByRole('article');
  await expect(cards).toHaveCount(12);
  const first = await cards.first().getByRole('heading').textContent();
  await pages.getByRole('link', { name: 'Next' }).click();
  await expect(page).toHaveURL(/[?&]page=2$/);
  await expect(page.getByRole('heading', { level: 1, name: 'Challenges' })).toBeVisible();
  await expect(cards.first().getByRole('heading')).not.toHaveText(first!);
  await expect(pages.getByRole('link', { name: 'Previous' })).toBeVisible();
});
test('organization logos load and can be paused or scrolled', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'no-preference' });
  await page.goto('/');
  await page.getByRole('button', { name: 'Decline', exact: true }).click();
  const logo = page.getByRole('img', { name: 'Google', exact: true });
  await page
    .getByRole('heading', { name: 'Organizations behind the challenges' })
    .scrollIntoViewIfNeeded();
  await expect
    .poll(() => logo.evaluate((i: HTMLImageElement) => i.naturalWidth))
    .toBeGreaterThan(0);
  // Logos that are still outside must be ready before the row brings them in.
  const missing = () =>
    page
      .locator('.partners img')
      .evaluateAll((all) => all.filter((i) => !(i as HTMLImageElement).naturalWidth).length);
  await expect.poll(missing).toBe(0);
  await page.getByRole('button', { name: 'Pause organization logos' }).click();
  await expect(page.getByRole('button', { name: 'Resume organization logos' })).toBeVisible();
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.reload();
  const row = page.getByRole('group', { name: 'Scroll through the organization logos' }).first();
  await row.focus();
  expect(await row.evaluate((e) => e.scrollWidth > e.clientWidth)).toBe(true);
});
