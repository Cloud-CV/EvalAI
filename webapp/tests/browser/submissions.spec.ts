import { test, expect } from '@playwright/test';
import { signIn } from './journeys';
const challenge = '/web/challenges/challenge-page/4/';
test('the host checks a team and cannot revoke approval after even one submission', async ({
  page,
}) => {
  await signIn(page, 'host', challenge + 'approval_team');
  await page.getByPlaceholder('Search teams or members').fill('Northstar');
  await page.getByRole('button', { name: 'Review Northstar' }).click();
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByText('participant_1', { exact: true })).toBeVisible();
  await expect(dialog.getByRole('button', { name: 'Revoke approval' })).toBeDisabled();
  await expect(dialog).toContainText('submissions');
  await dialog.getByRole('button', { name: 'Close dialog' }).click();
  await page.getByRole('link', { name: 'All submissions', exact: true }).click();
  await page.getByPlaceholder('Filter by team').fill('Northstar');
  await expect(page.locator('tbody tr')).toHaveCount(2);
  await page
    .getByRole('button', { name: /Inspect #/ })
    .first()
    .click();
  await expect(page.getByRole('dialog').getByText('Northstar', { exact: true })).toBeVisible();
  const download = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Input file', exact: true }).click();
  expect((await download).suggestedFilename()).toMatch(/^submission-\d+-input_file.txt$/);
});
test('a team member can inspect phase quotas, read history, update and restore method details', async ({
  page,
}) => {
  await signIn(page, 'participant_1', challenge + 'submission');
  await expect(page.getByRole('heading', { name: 'Submission limits' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Deregister team' })).toBeDisabled();
  await page.getByRole('link', { name: 'My submissions', exact: true }).first().click();
  await expect(page.locator('tbody tr')).toHaveCount(2);
  const open = async () => {
    await page
      .getByRole('button', { name: /Inspect #/ })
      .first()
      .click();
    await page.getByRole('button', { name: 'Edit details' }).click();
  };
  await open();
  const field = page.getByLabel('Method name', { exact: true });
  const original = await field.inputValue();
  for (const value of ['Northstar method v2', original]) {
    await field.fill(value);
    await page.getByRole('button', { name: 'Save changes' }).click();
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await page.reload();
    await open();
    await expect(field).toHaveValue(value);
  }
});
test('participant cannot reach a host-only action via a direct link', async ({ page }) => {
  await signIn(page, 'participant_1', challenge + 'approval_team');
  await expect(page.getByRole('heading', { name: 'This tab is unavailable' })).toBeVisible();
  await expect(page.getByRole('button', { name: /Review Northstar/ })).toHaveCount(0);
});
test('an exported submission link survives sign in and checks the viewer’s access', async ({
  page,
}) => {
  await signIn(page, 'participant_1', challenge + 'my-submission');
  const inspect = page.getByRole('button', { name: /Inspect #/ }).first();
  const label = (await inspect.getAttribute('aria-label')) || (await inspect.textContent());
  const id = label?.match(/#(\d+)/)?.[1];
  expect(id).toBeTruthy();
  await page.goto('/auth/logout');
  await expect(page).toHaveURL(/\/$/);
  const path = '/web/submission-files?challenge=4&submission=' + id + '&file=input_file';
  await page.goto(path);
  await expect(page).toHaveURL(/auth\/login/);
  await page.getByLabel('Username', { exact: true }).fill('participant_1');
  await page.getByLabel('Password', { exact: true }).fill('password');
  const next = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('status')).toContainText('Download started');
  expect((await next).suggestedFilename()).toContain('submission-' + id + '-input_file.');
  // CSV exports and today's site name the same file by its field.
  const exported = page.waitForEvent('download');
  await page.goto('/web/submission-files?submission=' + id + '&field=input_file');
  await expect(page.getByRole('status')).toContainText('Download started');
  expect((await exported).suggestedFilename()).toContain('submission-' + id + '-input_file.');
  await page.goto('/web/submission-files?key=missing');
  await expect(page.getByRole('alert')).toContainText('incomplete');
});
