import { type Page, expect } from '@playwright/test';
export async function signIn(page: Page, user: string, next = '') {
  await page.goto('/auth/login' + (next ? '?next=' + encodeURIComponent(next) : ''));
  await page.getByRole('button', { name: 'Decline', exact: true }).click();
  await page.getByLabel('Username', { exact: true }).fill(user);
  await page.getByLabel('Password', { exact: true }).fill('password');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page).not.toHaveURL(/\/auth\/login/);
}
export async function exampleSplit(page: Page) {
  const response = await page.request.get('/api/next/challenges/4/schedule/', {
    headers: { 'X-EvalAI-Request': 'web' },
  });
  expect(response.ok()).toBe(true);
  const { splits } = await response.json();
  const choice = splits.find(
    (s: { dataset_split_name: string; challenge_phase_name: string }) =>
      s.dataset_split_name === 'Residential' && s.challenge_phase_name === 'Development',
  );
  expect(choice.leaderboard_schema.labels).toContain('error rate');
  return String(choice.id);
}

export async function checkPrivateResult(page: Page, method: string, score: number) {
  const row = page.locator('tbody tr').filter({ hasText: method });
  await expect(row).toContainText('Private');
  await expect(async () => {
    await page.getByRole('button', { name: 'Refresh submissions' }).click();
    await expect(row).toContainText('finished', { timeout: 1000 });
  }).toPass({ timeout: 26000, intervals: [1000, 2500, 5000] });
  await row.getByRole('button', { name: /Inspect/ }).click();
  const file = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Results', exact: true }).click();
  const contents = await (await file).createReadStream();
  let json = '';
  for await (const chunk of contents) json += chunk;
  expect(JSON.parse(json).score).toBe(score);
}
