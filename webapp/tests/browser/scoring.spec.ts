import { test, expect } from '@playwright/test';
import { signIn, checkPrivateResult } from './journeys';

test('a private submission travels through Django, the queue and the isolated scoring worker', async ({
  page,
}) => {
  test.setTimeout(65000);
  await signIn(page, 'participant_4', '/web/challenges/challenge-page/3/submission');
  const method = 'Validation ' + Date.now();
  await page.getByRole('combobox', { name: 'Submission visibility' }).selectOption('false');
  await page.locator('input[type=file]').setInputFiles({
    name: 'predictions.json',
    mimeType: 'application/json',
    buffer: Buffer.from('[0,1,1,0,1,0,1,1]'),
  });
  await page.getByLabel('Method name', { exact: true }).fill(method);
  const submitted = page.waitForResponse(
    (r) => r.url().includes('/submit/') && r.request().method() === 'POST',
  );
  await page.getByRole('button', { name: 'Submit predictions' }).click();
  const response = await submitted;
  expect(response.status()).toBe(201);
  await expect(page).toHaveURL(/my-submission/);
  await checkPrivateResult(page, method, 87.5);
});
