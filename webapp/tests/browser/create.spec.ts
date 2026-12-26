import { test, expect } from '@playwright/test';
import { makeDraft } from './draft';
import { signIn } from './journeys';

test('setup leads to the GitHub template for the chosen host team', async ({ page }) => {
  await signIn(page, 'host', '/web/challenge-host-teams');
  await page.getByRole('link', { name: 'Create challenge', exact: true }).first().click();
  await expect(page.getByRole('link', { name: 'Open starter repository' })).toBeVisible();
  await expect(page.getByText(/Host team ID · \d+/)).toBeVisible();
  await expect(page.getByRole('button', { name: /draft|ZIP/i })).toHaveCount(0);
});
test('a host can find a private draft, change its cover and remove it by exact name', async ({
  page,
}) => {
  const title = 'Browser test ' + Date.now();
  const id = makeDraft(title);
  const dialog = page.getByRole('dialog');
  await signIn(page, 'host', '/web/challenges/challenge-page/' + id + '/manage');
  await expect(page.locator('main h1')).toHaveText(title);
  await expect(page.getByRole('heading', { name: 'Publishing' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Private', exact: true })).toBeVisible();
  await page.locator('main').getByRole('link', { name: 'Hosted challenges', exact: true }).click();
  await page.getByRole('button', { name: /^Drafts/ }).click();
  const draft = page.locator('article').filter({ hasText: title });
  await expect(draft.getByText('Private', { exact: true })).toBeVisible();
  await draft.getByRole('link', { name: title, exact: true }).click();
  await page.locator('main').getByRole('link', { name: 'Manage challenge', exact: true }).click();
  await page.getByRole('button', { name: 'Page content' }).click();
  await page.getByRole('button', { name: 'Replace cover' }).click();
  await dialog.locator('input[type=file]').setInputFiles('public/mark.png');
  await dialog.getByRole('button', { name: 'Upload file' }).click();
  await expect(dialog).toHaveCount(0);
  await expect
    .poll(() =>
      page
        .locator('.headline .cover img')
        .evaluateAll((images) => images.some((img) => (img as HTMLImageElement).naturalWidth > 0)),
    )
    .toBe(true);
  const source = await page.locator('.headline .cover img').getAttribute('src');
  expect(source).toMatch(/^\/api\/next\/challenges\/\d+\/cover\/$/);
  const other = await page.context().browser()!.newContext();
  try {
    const result = await other.request.get(new URL(source!, page.url()).href, {
      headers: { 'x-evalai-request': 'web' },
    });
    expect(result.status()).toBe(404);
  } finally {
    await other.close();
  }
  await page.getByRole('button', { name: 'General', exact: true }).click();
  await page.getByRole('button', { name: 'Delete challenge' }).click();
  await dialog.getByRole('textbox').fill(title);
  await dialog.getByRole('button', { name: 'Delete challenge' }).click();
  await expect(page.getByRole('heading', { name: 'Hosted challenges', exact: true })).toBeVisible();
  await expect(page.getByText(title, { exact: true })).toHaveCount(0);
});
test('only the host sees the badge and can copy its code', async ({ page, browser }) => {
  await signIn(page, 'host', '/web/challenges/challenge-page/4/overview');
  const badge = page.getByRole('img', { name: 'Powered by EvalAI' });
  await expect(badge).toBeVisible();
  expect(await badge.evaluate((img: HTMLImageElement) => img.naturalWidth)).toBeGreaterThan(0);
  const image = await page.request.get(new URL('/powered-by-evalai.svg', page.url()).href);
  expect(image.headers()['content-type']).toContain('image/svg+xml');
  expect(image.headers()['cross-origin-resource-policy']).toBe('cross-origin');
  await page.getByRole('button', { name: 'Get badge' }).click();
  await expect(page.getByRole('button', { name: 'Copy Markdown' })).toBeVisible();
  await page.getByRole('button', { name: 'Copy HTML' }).click();
  await expect(page.getByText(/HTML copied|copy it manually/)).toBeVisible();
  const other = await browser.newContext();
  try {
    const visitor = await other.newPage();
    await visitor.goto(new URL('/web/challenges/challenge-page/4/overview', page.url()).href);
    await expect(visitor.getByRole('heading', { name: 'Challenge details' })).toBeVisible();
    await expect(visitor.getByRole('img', { name: 'Powered by EvalAI' })).toHaveCount(0);
    await expect(visitor.getByRole('button', { name: 'Get badge' })).toHaveCount(0);
  } finally {
    await other.close();
  }
});
