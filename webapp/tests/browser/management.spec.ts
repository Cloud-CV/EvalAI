import { test, expect } from '@playwright/test';
import { signIn } from './journeys';
const manage = '/web/challenges/challenge-page/4/manage';
test('host edits settings, verifies persistence and restores the original state', async ({
  page,
}) => {
  await signIn(page, 'host', manage);
  await expect(page.getByRole('heading', { name: 'Publishing' })).toBeVisible();
  const rename = page.getByRole('button', { name: 'Rename challenge' });
  const title = page.getByRole('textbox', { name: 'Challenge title', exact: true });
  const dialog = page.getByRole('dialog');
  await rename.click();
  const original = await title.inputValue();
  try {
    await title.fill('Urban Scene Parsing (review)');
    await dialog.getByRole('button', { name: 'Save changes' }).click();
    await expect(dialog).toHaveCount(0);
    await page.reload();
    await expect(page.locator('main h1')).toHaveText('Urban Scene Parsing (review)');
    await page.getByRole('button', { name: 'Activity', exact: true }).click();
    await expect(page.getByText('Updated title').first()).toBeVisible();
  } finally {
    await page.goto(manage);
    await rename.click();
    await title.fill(original);
    const save = dialog.getByRole('button', { name: 'Save changes' });
    if (await save.isEnabled()) await save.click();
    else await dialog.getByRole('button', { name: 'Cancel' }).click();
    await expect(dialog).toHaveCount(0);
    await expect(page.locator('main h1')).toHaveText(original);
  }
  await page.getByRole('button', { name: 'Open registration', exact: true }).click();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(page.getByRole('button', { name: 'Open registration', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Phases & limits', exact: true }).click();
  await expect(page.getByLabel('Concurrent', { exact: true })).toHaveValue('3');
  await page.getByRole('button', { name: 'Page content', exact: true }).click();
  await page.getByRole('button', { name: 'Edit overview', exact: true }).click();
  await expect(dialog.getByRole('heading', { name: 'What to predict' })).toBeVisible();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await page.getByRole('button', { name: 'General', exact: true }).click();
  await page.getByRole('button', { name: 'Delete challenge', exact: true }).click();
  await expect(dialog.getByRole('button', { name: 'Delete challenge' })).toBeDisabled();
});
test('dirty content cannot be lost through a dialog and registration changes ask first', async ({
  page,
}) => {
  await signIn(page, 'host', manage + '?panel=content');
  const field = page.getByLabel('Short description');
  const edit = page.getByRole('button', { name: 'Edit overview', exact: true });
  await expect(edit).toBeEnabled();
  const previous = await field.inputValue();
  await field.fill('Unsaved temporary text');
  await expect(edit).toBeDisabled();
  await expect(page.getByRole('button', { name: 'Replace cover' })).toBeDisabled();
  await page.getByRole('button', { name: 'Discard', exact: true }).click();
  await expect(field).toHaveValue(previous);
  await expect(edit).toBeEnabled();
  await page.getByRole('button', { name: 'Registration', exact: true }).click();
  await page.getByRole('button', { name: 'Open registration', exact: true }).click();
  await expect(page.getByRole('dialog')).toContainText('Eligible teams can register');
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  const approval = page.getByRole('switch', { name: 'Require team approval' });
  await expect(approval).toBeChecked();
  await approval.focus();
  await page.keyboard.press('Space');
  await expect(approval).not.toBeChecked();
  await page.getByRole('button', { name: 'Discard', exact: true }).click();
  await expect(approval).toBeChecked();
  await page.goto(manage + '?panel=leaderboard');
  await expect(page.getByLabel('Metric name').first()).toBeDisabled();
  await expect(page.getByRole('button', { name: 'Add metric' })).toBeDisabled();
});
test('a host who runs the evaluation finds the challenge ID and queue name for the worker', async ({
  page,
}) => {
  // Only this page sees the change. The stored challenge keeps its local evaluator.
  await page.route('**/api/next/challenges/4/settings/', async (route) => {
    const response = await route.fetch();
    const settings = await response.json();
    settings.challenge.remote_evaluation = true;
    settings.queue = 'urban-scene-queue';
    await route.fulfill({ response, json: settings });
  });
  await signIn(page, 'host', manage + '?panel=workers');
  await expect(page.getByRole('heading', { name: 'Remote evaluation' })).toBeVisible();
  await expect(page.getByText('urban-scene-queue', { exact: true })).toBeVisible();
});
