import { test, expect } from '@playwright/test';
import { randomBytes } from 'node:crypto';
import { signIn } from './journeys';
import { openMail } from './mail';

test('host invitation opens in a fresh browser and returns to the challenge after setup', async ({
  page,
  browser,
}) => {
  const email = 'invite-' + randomBytes(6).toString('hex') + '@example.test';
  const password = randomBytes(20).toString('base64url');
  await signIn(page, 'host', '/web/challenges/challenge-page/2/manage?panel=access');
  await page.getByRole('button', { name: 'Registration', exact: true }).click();
  await page.getByRole('button', { name: 'Invite participants' }).click();
  await page.getByLabel('Email addresses', { exact: true }).fill(email);
  await page.getByRole('button', { name: 'Create local invitations' }).click();
  await expect(page.getByText('Invitations created.')).toBeVisible();
  const guest = await browser.newPage({ baseURL: new URL(page.url()).origin });
  try {
    await openMail(guest, email, '/accept-invitation/');
    const click = (name: string) => guest.getByRole('button', { name, exact: true }).click();
    await click('Decline');
    await expect(guest.getByRole('heading', { name: 'Accept invitation' })).toBeVisible();
    await expect(guest.getByLabel('First name')).toHaveAttribute('autocomplete', 'given-name');
    await expect(guest.getByLabel('Last name')).toHaveAttribute('autocomplete', 'family-name');
    for (const [name, value] of Object.entries({
      'First name': 'Mira',
      'Last name': 'Chu',
      Password: password,
      'Confirm password': password,
    })) {
      await guest.getByLabel(name, { exact: true }).fill(value);
    }
    await click('Accept invitation');
    await guest.locator('main').getByRole('link', { name: 'Sign in', exact: true }).click();
    await guest.getByLabel('Username', { exact: true }).fill(email);
    await guest.getByLabel('Password', { exact: true }).fill(password);
    await click('Sign in');
    await expect(guest).toHaveURL(/challenge-page\/2\/participate/);
  } finally {
    await guest.close();
  }
});

test('a missing invitation has a recovery path', async ({ page }) => {
  await page.goto('/accept-invitation/invalid');
  await page.getByRole('button', { name: 'Decline' }).click();
  await expect(page.getByRole('heading', { name: 'Invitation unavailable' })).toBeVisible();
  await expect(page.locator('main').getByRole('link', { name: 'Browse challenges' })).toBeVisible();
});
