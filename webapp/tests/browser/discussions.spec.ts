import { test, expect } from '@playwright/test';
import { signIn } from './journeys';
const path = '/web/challenges/challenge-page/4/discussions';
test('discussions support phase filtering, host answers, search and moderation', async ({
  page,
}) => {
  const title = 'Which labels are accepted? ' + Date.now();
  await signIn(page, 'host', path);
  const button = (name: string) => page.getByRole('button', { name, exact: true });
  await button('Ask a question').click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('Phase').selectOption({ label: 'Development' });
  await dialog.getByLabel('Question title').fill(title);
  await dialog.getByLabel('Details').fill('I need help with the file format.');
  await button('Post question').click();
  await expect(page.getByRole('heading', { name: title })).toBeVisible();
  await page.getByLabel('Your reply').fill('Use the numeric labels.');
  await button('Post reply').click();
  await button('Pin answer').click();
  await page.reload();
  await expect(page.getByText('Pinned answer', { exact: true })).toBeVisible();
  await button('All discussions').click();
  await page.getByLabel('Search discussions').fill('numeric labels');
  await button('Search').click();
  await page.getByLabel('Filter by phase').selectOption({ label: 'Final' });
  await expect(page.getByRole('heading', { name: 'No matching discussions' })).toBeVisible();
  await page.getByLabel('Filter by phase').selectOption({ label: 'Development' });
  await page.getByRole('link', { name: title }).click();
  await button('Remove discussion').click();
  await dialog.getByRole('button', { name: 'Remove', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'No matching discussions' })).toBeVisible();
});
