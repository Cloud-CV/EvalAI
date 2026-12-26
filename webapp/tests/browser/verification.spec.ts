import { test, expect, type Page } from '@playwright/test';
import { readFile } from 'node:fs/promises';
import { randomBytes } from 'node:crypto';
import { openMail } from './mail';
import { signIn } from './journeys';

test('permission feedback offers a route back without a redundant email prompt', async ({
  page,
}) => {
  await signIn(page, 'participant_1', '/web/permission-denied?next=%2Fweb%2Fdashboard');
  await expect(page.getByRole('heading', { name: 'Access restricted' })).toBeVisible();
  await expect(page.getByText('Resend verification')).toHaveCount(0);
  await page.getByRole('link', { name: 'Try again' }).click();
  await expect(page).toHaveURL(/web\/dashboard$/);
});
async function signedUp(page: Page) {
  const name = 'flow-' + randomBytes(7).toString('hex'),
    email = name + '@example.test';
  const password = randomBytes(20).toString('base64url');
  const field = (text: string) => page.getByLabel(text, { exact: true });
  const click = (name: string) => page.getByRole('button', { name, exact: true }).click();
  await page.goto('/auth/signup?next=%2Fweb%2Fteams');
  await click('Decline');
  await field('Username').fill(name);
  await field('Email').fill(email);
  await field('Password').fill(password);
  await field('Confirm password').fill(password);
  await click('Create account');
  await expect(page.getByRole('heading', { name: 'Verify your email' })).toBeVisible();
  await page.goto('/web/dashboard');
  await expect(page.getByText(/limited privileges/i)).toBeVisible();
  await page.goto('/web/permission-denied?next=%2Fweb%2Fteams');
  await expect(page.getByRole('button', { name: 'Resend verification' })).toBeVisible();
  await openMail(page, email, '/auth/api/auth/registration/');
  await click('Verify email');
  await page.getByRole('link', { name: 'Continue', exact: true }).click();
  await expect(page).toHaveURL(/web\/teams$/);
  return { field, click, email, name, password };
}
test('signup, mail confirmation, remembered destination and account recovery', async ({ page }) => {
  const { field, click, email, name } = await signedUp(page);
  await page.goto('/auth/logout');
  await expect(page).toHaveURL(/\/$/);
  await page.goto('/auth/reset-password');
  await field('Email').fill(email);
  await click('Send reset link');
  await expect(page.getByRole('status')).toContainText('If this email is registered');
  await openMail(page, email, '/auth/api/password/');
  const updated = randomBytes(20).toString('base64url');
  await field('New password').fill(updated);
  await field('Confirm password').fill(updated);
  await click('Update password');
  await page.getByRole('link', { name: 'Continue', exact: true }).click();
  await field('Username').fill(name);
  await field('Password').fill(updated);
  await click('Sign in');
  await expect(page).toHaveURL(/web\/challenges\/list$/);
});
test('changing an address is pending until verified and the new credential works until deactivation', async ({
  page,
}) => {
  const { field, click, name, email, password } = await signedUp(page);
  const profile = '/web/profile/update-profile';
  const nextEmail = name + '-new@example.test';
  await page.goto(profile + '?verify=1');
  await field('New email').fill(nextEmail);
  await click('Update address');
  await expect(page.getByRole('status')).toContainText('Check your inbox');
  await page.reload();
  await expect(page.locator('main')).toContainText(email);
  await expect(page.locator('main')).toContainText(nextEmail);
  await openMail(page, nextEmail, '/auth/api/auth/registration/');
  await click('Verify email');
  await expect(page.getByRole('link', { name: 'Continue', exact: true })).toBeVisible();
  await page.goto(profile);
  await expect(page.locator('main')).toContainText(nextEmail);
  await page.getByRole('link', { name: 'API access' }).click();
  await click('View token');
  await expect(page.getByRole('dialog').locator('code')).toHaveCount(0);
  await click('Show token');
  const code = page.getByRole('dialog').locator('code');
  await expect(code).not.toBeEmpty();
  const old = await code.textContent();
  await click('Refresh token');
  await click('Cancel');
  expect((await code.textContent()) === old).toBe(true);
  await click('Refresh token');
  await click('Confirm refresh');
  await click('Show token');
  await expect
    .poll(
      async () =>
        (await code.isVisible()) &&
        !!(await code.textContent()) &&
        (await code.textContent()) !== old,
    )
    .toBe(true);
  const file = page.waitForEvent('download');
  await click('Download');
  const saved = await file;
  expect(saved.suggestedFilename()).toBe('token.json');
  const savedToken = JSON.parse(await readFile(await saved.path(), 'utf8'));
  expect(savedToken.token === (await code.textContent())).toBe(true);
  expect(Date.parse(savedToken.expires_at)).toBeGreaterThan(Date.now());
  await click('Hide token');
  await expect(code).toHaveCount(0);
  await saved.delete();
  await click('Close dialog');
  await page.getByRole('link', { name: 'Change password' }).click();
  const next = randomBytes(20).toString('base64url');
  await field('Current password').fill(password);
  await field('New password').fill(next);
  await field('Confirm new password').fill(next);
  await click('Save password');
  await expect(page).toHaveURL(/\/auth\/login$/);
  const signInAgain = async () => {
    await field('Username').fill(name);
    await field('Password').fill(next);
    await click('Sign in');
  };
  await signInAgain();
  await expect(page).toHaveURL(/web\/challenges\/list$/);
  await page.goto('/web/profile/deactivate-account');
  await field('Username').fill(name);
  await click('Deactivate account');
  await expect(page).toHaveURL(/\/auth\/login$/);
  await signInAgain();
  await expect(page.getByRole('alert')).toBeVisible();
});
