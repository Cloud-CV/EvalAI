import { readFile } from 'node:fs/promises';
import { expect, test } from '@playwright/test';
import { signIn } from './journeys';
const challenge = '/web/challenges/challenge-page/4/';
test('team, method, ID and status combine in host history and selected-column JSON exports', async ({
  page,
}) => {
  await signIn(page, 'host', challenge + 'my-challenge-all-submission');
  await page.getByPlaceholder('Filter by team').fill('Northstar');
  await page.getByPlaceholder('Filter by method').fill('v2');
  await page.getByLabel('Filter by status').selectOption('finished');
  await expect(page.locator('tbody tr')).toHaveCount(1);
  const id = (await page.locator('tbody tr td').first().innerText()).replace('#', '');
  await page.getByPlaceholder('Submission ID').fill(id);
  await page.getByRole('button', { name: 'Export', exact: true }).click();
  const modal = page.getByRole('dialog');
  await modal.getByLabel('Format', { exact: true }).selectOption('json');
  const save = page.waitForEvent('download');
  await modal.getByRole('button', { name: 'Download JSON' }).click();
  const file = await save;
  expect(file.suggestedFilename()).toContain('.json');
  const data = JSON.parse(await readFile(await file.path(), 'utf8'));
  expect(data).toHaveLength(1);
  expect(data[0]).toMatchObject({
    id: Number(id),
    participant_team: 'Northstar',
    status: 'finished',
  });
  expect(data[0].scores).toEqual(
    expect.arrayContaining([expect.objectContaining({ metric: 'score' })]),
  );
  expect(data[0]).not.toHaveProperty('participant_team_members_email_ids');
  await page.getByRole('button', { name: 'Inspect #' + id }).click();
  await expect(modal.getByRole('heading', { name: 'Scores' })).toBeVisible();
  await expect(modal.getByRole('button', { name: /Make public|Make private/ })).toHaveCount(0);
  await modal.getByRole('button', { name: /^(Flag submission|Remove flag)$/ }).click();
  await expect(modal).toContainText('rankings');
  await modal.getByRole('button', { name: 'Cancel', exact: true }).click();
  await modal.getByRole('button', { name: 'Close dialog' }).click();
  await page.getByPlaceholder('Submission ID').fill('999999');
  await expect(page.getByText('No matching submissions')).toBeVisible();
  await page.getByRole('button', { name: 'Clear filters' }).click();
  await expect(page.locator('tbody tr').first()).toBeVisible();
});
test('failure count links lead to matching submissions for the selected phase', async ({
  page,
}) => {
  await signIn(page, 'host', '/web/host-analytics?challenge=4');
  const failures = page.getByRole('link', { name: /failed submissions in/i }).first();
  await expect(failures).toBeVisible();
  const total = Number(await failures.innerText());
  await failures.click();
  await expect(page.getByLabel('Filter by status')).toHaveValue('failed');
  await expect(page.locator('tbody tr')).toHaveCount(total);
  await expect(page.locator('tbody tr').first()).toContainText('failed');
});
test('participants can inspect their own scores and export the filtered CSV', async ({ page }) => {
  await signIn(page, 'participant_1', challenge + 'my-submission');
  await page.getByPlaceholder('Filter by method').fill('v2');
  await expect(page.locator('tbody tr')).toHaveCount(1);
  await page.getByRole('button', { name: /Inspect #/ }).click();
  const modal = page.getByRole('dialog');
  await expect(modal.getByRole('heading', { name: 'Scores' })).toBeVisible();
  await expect(modal.getByRole('button', { name: /Flag submission|Remove flag/ })).toHaveCount(0);
  await modal.getByRole('button', { name: 'Close dialog' }).click();
  await page.getByRole('button', { name: 'Export', exact: true }).click();
  const save = page.waitForEvent('download');
  await modal.getByRole('button', { name: 'Download CSV' }).click();
  const contents = await readFile(await (await save).path(), 'utf8');
  expect(contents).toContain('Northstar');
  expect(contents).toContain('Scores');
  expect(contents).not.toContain('Member emails');
  expect(contents.trim().split('\r\n')).toHaveLength(2);
});
