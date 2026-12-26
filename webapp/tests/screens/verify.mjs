import { chromium } from '@playwright/test';
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import { resolve } from 'node:path';

const browser = await chromium.launch({ channel: 'chrome', headless: true });
try {
  const page = await browser.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.name));
  page.on('requestfailed', (r) => errors.push(r.url()));
  page.setDefaultTimeout(3500);
  await page.goto(pathToFileURL(resolve('.local/screens/index.html')).href);
  const all = page.locator('article:visible');
  const count = await all.count();
  assert.ok(count >= 70);
  const checkWidth = async (width) => {
    await page.setViewportSize({ width, height: 850 });
    await page.evaluate(() => document.fonts.ready);
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    assert.ok(overflow <= 1, 'Overflow at ' + width);
  };
  await checkWidth(1280);
  await page.screenshot({ path: '.local/screens/gallery.png' });
  await page.locator('[data-role=host]').click();
  await page.getByRole('searchbox').fill('Rehearsal');
  assert.equal(await all.count(), 1);
  await all.first().getByRole('button').click();
  const modal = page.getByRole('dialog');
  await modal.waitFor();
  assert.match(
    await modal.getByRole('link', { name: /EvalAI/ }).getAttribute('href'),
    /tool=rehearsal/,
  );
  await modal.getByRole('button', { name: 'Phone' }).click();
  await page.locator('#capture').evaluate((img) => img.decode());
  assert.equal(await page.locator('#capture').evaluate((img) => img.naturalWidth), 390);
  await page.keyboard.press('Escape');
  await page.locator('[data-role=all]').click();
  await page.getByRole('searchbox').fill('');
  assert.equal(await all.count(), count);
  await checkWidth(320);
  await all.first().getByRole('button').click();
  await page.keyboard.press('ArrowRight');
  await page.locator('#capture').evaluate((img) => img.decode());
  assert.match(await modal.innerText(), /Sign in/);
  assert.equal(await page.locator('dialog').evaluate((d) => d.scrollWidth - d.clientWidth), 0);
  assert.deepEqual(errors, []);
  console.log(
    'Gallery passed for ' +
      count +
      ' views, both device sizes, search, links and keyboard interaction.',
  );
} finally {
  await browser.close();
}
