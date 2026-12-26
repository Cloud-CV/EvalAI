import { expect, test } from '@playwright/test';

test('a missing route returns to the catalog and a failed read retries only on request', async ({
  page,
}) => {
  await page.goto('/web/missing-example');
  await page.getByRole('button', { name: 'Decline' }).click();
  await expect(page.getByRole('heading', { name: 'Page not found' })).toBeVisible();
  let attempts = 0;
  const endpoint = '**/api/next/catalog/';
  // Development Strict Mode cancels an initial render. Count real HTTP responses.
  page.on('response', (r) => {
    if (r.url().endsWith(endpoint.slice(2))) attempts++;
  });
  await page.route(endpoint, async (route) => {
    expect(route.request().method()).toBe('GET');
    await route.fulfill({ status: 503, json: { detail: 'Catalog temporarily unavailable' } });
  });
  await page.getByRole('link', { name: 'Browse challenges' }).click();
  await expect(page.getByRole('alert')).toContainText('Catalog temporarily unavailable');
  expect(attempts).toBe(1);
  await page.unroute(endpoint);
  await page.getByRole('button', { name: 'Retry' }).click();
  await expect(page.getByRole('link', { name: 'Urban Scene Parsing', exact: true })).toBeVisible();
  expect(attempts).toBe(2);
});

test('loading, an empty list, and a failed request have distinct presentations', async ({
  page,
}) => {
  let resolve!: () => void;
  const gate = new Promise<void>((done) => {
    resolve = done;
  });
  await page.route('**/api/next/catalog/', async (route) => {
    await gate;
    await route.fulfill({
      status: 200,
      json: { count: 0, results: [], next: null, previous: null },
    });
  });
  // A direct visit arrives with its challenges. Moving here within the app loads them.
  await page.goto('/about');
  await page.getByRole('button', { name: 'Decline' }).click();
  await page.getByRole('link', { name: 'Browse challenges' }).click();
  try {
    await expect(page.locator('main .loading')).toBeVisible();
  } finally {
    resolve();
  }
  await expect(page.getByText('No matching challenges')).toBeVisible();
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(page.getByRole('button', { name: /^Upcoming/ })).toHaveCount(0);
});
