import { test, expect } from '@playwright/test';
import { signIn } from './journeys';

const tools = '/web/challenges/challenge-page/4/manage?panel=runs';
test('phase retry stages scores, reports invalid predictions and can be discarded', async ({
  page,
}) => {
  await signIn(page, 'host', tools);
  const btn = (name: string) => page.getByRole('button', { name, exact: true });
  await btn('Preview run').click();
  const dialog = page.getByRole('dialog');
  await expect(dialog).toContainText('4 entries');
  await btn('Start run').click();
  await expect(dialog).toHaveCount(0);
  await expect(
    page.getByText('2 ready · 2 failed · 0 pending', { exact: true }).first(),
  ).toBeVisible({ timeout: 11000 });
  await btn('Discard run').click();
  await dialog.getByRole('button', { name: 'Discard results' }).click();
  await expect(dialog).toHaveCount(0);
  await expect(page.getByText('Discarded', { exact: true }).first()).toBeVisible();
});
test('preview eligible teams without changing the final phase, then rehearse the reference score', async ({
  page,
}) => {
  await signIn(page, 'host', tools);
  const btn = (name: string) => page.getByRole('button', { name, exact: true });
  await btn('Final evaluation').click();
  await btn('Preview run').click();
  await expect(page.getByRole('dialog')).toContainText('8 teams');
  await btn('Cancel').click();
  await btn('Launch rehearsal').click();
  await page.getByLabel('Expected score').fill('87.5');
  await btn('Preview run').click();
  await btn('Start rehearsal').click();
  await expect(page.getByText('Reference passed', { exact: true }).first()).toBeVisible({
    timeout: 11000,
  });
  const download = page.waitForEvent('download');
  await btn('Download report').click();
  const source = await (await download).createReadStream();
  let json = '';
  for await (const chunk of source) json += chunk;
  const report = JSON.parse(json);
  expect(report.comparison).toMatchObject({ passed: true, actual: 87.5 });
  expect(report.configuration.sample_only).toBe(true);
  expect(report.evaluator).toBeTruthy();
});
