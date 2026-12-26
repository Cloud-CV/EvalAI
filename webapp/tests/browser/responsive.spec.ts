import { expect, test } from '@playwright/test';
import { signIn } from './journeys';

for (const [account, path, role] of [
  ['host', 'hosted-challenges', 'article'],
  ['participant_1', 'teams', 'table'],
  ['host', 'host-analytics', 'table'],
  ['host', 'challenge-host-teams', 'table'],
] as const) {
  test(path + ' fits narrow screens even on a direct visit', async ({ page }) => {
    await page.setViewportSize({ width: 320, height: 795 });
    await signIn(page, account, '/web/' + path);
    await expect(page.getByRole(role).first()).toBeVisible();
    await page.evaluate(() => document.fonts.ready);
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth),
    ).toBeLessThanOrEqual(1);
    if (path === 'hosted-challenges') {
      const card = page.locator('article').filter({ hasText: 'Urban Scene Parsing' });
      await expect(card).toContainText('Admin approved');
      await expect(card).toContainText('Public');
    }
    if (path === 'host-analytics') {
      await expect(page.getByRole('table')).toContainText(/Starts .* UTC/);
      await expect(page.getByRole('table')).toContainText(/Ends .* UTC/);
    }
  });
}
test('catalog details reveal dates with time zone, tags and organizer without navigating', async ({
  page,
}) => {
  await page.goto('/web/challenges/list');
  await page.getByRole('button', { name: 'Decline' }).click();
  await page.getByRole('button', { name: 'Dates and tags for Urban Scene Parsing' }).click();
  const dialog = page.getByRole('dialog');
  await expect(dialog).toContainText('Starts');
  await expect(dialog).toContainText(/Ends.* UTC/);
  await expect(dialog).toContainText('EvalAI Demo Lab');
  await expect(dialog).toContainText('Tags');
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
});
