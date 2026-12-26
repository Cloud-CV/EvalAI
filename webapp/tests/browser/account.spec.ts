import { test, expect } from '@playwright/test';
import { signIn } from './journeys';
test('sign in lands in Challenges and stays signed in on reload until logout', async ({ page }) => {
  await signIn(page, 'explorer');
  await expect(page).toHaveURL(/\/web\/challenges\/list$/);
  await page.reload();
  await expect(page.getByRole('link', { name: 'Sign out' })).toBeVisible();
  await page.getByRole('link', { name: 'Sign out' }).click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole('link', { name: 'Sign in', exact: true })).toBeVisible();
  await expect(page.getByRole('dialog')).toHaveCount(0);
});
test('edits a profile and restores it, token access is opt-in, deactivation requires username', async ({
  page,
}) => {
  await signIn(page, 'explorer', '/web/profile/update-profile');
  await expect(page.getByText(/\d+% complete/)).toBeVisible();
  const edit = page.getByRole('button', { name: 'Edit affiliation', exact: true });
  await edit.click();
  const field = page.getByLabel('Affiliation', { exact: true });
  const old = await field.inputValue();
  await field.fill('Demo Institute');
  await page.getByRole('button', { name: 'Save changes' }).click();
  await expect(page.locator('main')).toContainText('Demo Institute');
  await page.reload();
  await edit.click();
  await expect(field).toHaveValue('Demo Institute');
  await field.fill(old);
  await page.getByRole('button', { name: 'Save changes' }).click();
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await page.getByRole('link', { name: 'API access' }).click();
  await page.getByRole('button', { name: 'View token' }).click();
  await expect(page.getByRole('dialog').locator('code')).toHaveCount(0);
  await page.getByRole('button', { name: 'Show token' }).click();
  await expect(page.getByRole('dialog').locator('code')).not.toBeEmpty();
  await page.getByRole('button', { name: 'Close dialog' }).click();
  await page.getByRole('link', { name: 'Deactivate account' }).click();
  await expect(page.getByRole('button', { name: 'Deactivate account' })).toBeDisabled();
});
test('ending the session clears a second tab that is showing private information', async ({
  page,
  context,
}) => {
  await signIn(page, 'explorer', '/web/profile/auth-token');
  const other = await context.newPage();
  await other.goto('/web/profile/auth-token');
  await other.getByRole('button', { name: 'View token' }).click();
  await other.getByRole('button', { name: 'Show token' }).click();
  await expect(other.locator('dialog code')).not.toBeEmpty();
  await page.getByRole('link', { name: 'Sign out' }).click();
  await expect(page).toHaveURL(/\/$/);
  await expect(other.locator('dialog')).toHaveCount(0);
  await expect(other).toHaveURL(/auth\/login/);
  await other.close();
});
