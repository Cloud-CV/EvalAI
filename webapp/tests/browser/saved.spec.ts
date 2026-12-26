import { test, expect } from '@playwright/test';
import { signIn } from './journeys';
test('starred and joined filters survive navigation and reload across dates', async ({ page }) => {
  await signIn(page, 'participant_1', '/web/challenges/');
  await expect(page).toHaveURL(/\/web\/challenges\/list$/);
  const star = page.getByRole('button', { name: 'Star Urban Scene Parsing', exact: true });
  const remove = page.getByRole('button', { name: 'Unstar Urban Scene Parsing', exact: true });
  await star.click();
  await expect(remove).toBeVisible();
  await page.getByRole('button', { name: 'Starred', exact: true }).click();
  await expect(page.locator('article')).toHaveCount(1);
  await page.reload();
  await expect(remove).toBeVisible();
  await page.getByRole('combobox', { name: 'Sort by' }).selectOption('teams');
  await expect(page).toHaveURL(/sort=teams/);
  await page.getByRole('link', { name: 'Urban Scene Parsing', exact: true }).click();
  await remove.click();
  await expect(star).toBeVisible();
  await page.goBack();
  await expect(page.getByText('No matching challenges')).toBeVisible();
  await page.getByRole('button', { name: 'Joined', exact: true }).click();
  await expect(page.getByRole('link', { name: 'Urban Scene Parsing', exact: true })).toBeVisible();
  await page.getByRole('button', { name: /Past/ }).first().click();
  await expect(page.locator('article').first()).toBeVisible();
});
test('keyboard search retains team and joined filters, and never opens a hidden match', async ({
  page,
}) => {
  await signIn(page, 'participant_1');
  await page.goto('/web/challenges/list?collection=joined&sort=teams&team=1&period=past&page=2');
  const box = page.getByRole('combobox', { name: 'Search all challenges' });
  await box.fill('a');
  const options = page.getByRole('option').and(page.locator('[aria-selected]'));
  await expect(options.last()).toBeVisible();
  await box.press('ArrowUp');
  await expect(options.last()).toHaveAttribute('aria-selected', 'true');
  await box.fill('Urban Scene');
  await box.press('Enter');
  await expect(page).toHaveURL(/q=Urban/);
  await expect(page).toHaveURL(/collection=joined/);
  await expect(page).toHaveURL(/team=1/);
  await expect(page).toHaveURL(/sort=teams/);
  await expect(page).not.toHaveURL(/period=|page=/);
  await page.getByRole('button', { name: 'Clear search' }).click();
  await expect(box).toHaveValue('');
  await box.press('ArrowDown');
  await box.press('Enter');
  await expect(page).toHaveURL(/challenges\/list\?collection=joined&sort=teams&team=1$/);
});
