import { expect, test } from '@playwright/test';
import { signIn } from './journeys';
for (const choice of ['Accept', 'Decline'])
  test('privacy remembers ' + choice + ' across contact and reload', async ({ page }) => {
    await page.goto('/privacy-policy');
    await page.getByRole('dialog').getByRole('button', { name: choice }).click();
    const current = page.getByText(
      'Current choice · ' + (choice === 'Accept' ? 'Accepted' : 'Declined'),
    );
    await expect(current).toBeVisible();
    await page.goto('/contact');
    await expect(page.getByRole('heading', { name: 'Contact us' })).toBeVisible();
    await page.reload();
    await expect(page.getByRole('heading', { name: 'Contact us' })).toBeVisible();
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await page.goto('/');
    await expect(page.getByRole('region', { name: 'Featured challenges' })).toBeVisible();
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await page.goto('/privacy-policy');
    await expect(current).toBeVisible();
    await expect(page.getByRole('dialog')).toHaveCount(0);
  });
test('guest contact saves to the local outbox and the directory comes from Django', async ({
  page,
}) => {
  await page.goto('/contact');
  await page.getByRole('button', { name: 'Decline', exact: true }).click();
  await page.getByLabel('Name', { exact: true }).fill('EvalAI test');
  await page.getByLabel('Email', { exact: true }).fill('example@example.com');
  await page.getByLabel('Message', { exact: true }).fill('Test from the local browser suite.');
  await page.getByRole('button', { name: 'Send message' }).click();
  await expect(page.getByText('Message saved in the local outbox.')).toBeVisible();
  await page.goto('/team');
  await expect(page.getByRole('heading', { name: 'Core team', exact: true })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Contributors', exact: true })).toBeVisible();
});
test('signed-in contact locks the account identity', async ({ page }) => {
  await signIn(page, 'explorer');
  await page.goto('/contact');
  const name = page.getByLabel('Name', { exact: true }),
    email = page.getByLabel('Email', { exact: true });
  await expect(name).toHaveValue('explorer');
  await expect(email).toHaveValue('explorer@example.com');
  for (const field of [name, email]) {
    await expect(field).not.toBeEditable();
    await expect(field).not.toHaveCSS('background-color', 'rgb(255, 255, 255)');
  }
  await expect(page.getByText('Your name and email come from your account.')).toBeVisible();
});
