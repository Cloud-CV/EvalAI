import { expect, test } from '@playwright/test';
import { signIn } from './journeys';
test('select a participant team, read terms, join, then deregister before submitting', async ({
  page,
}) => {
  const name = 'Entry team ' + Date.now();
  const dialog = page.getByRole('dialog');
  const button = (name: string) => page.getByRole('button', { name, exact: true });
  const card = page.locator('article').filter({ hasText: name });
  await signIn(page, 'explorer', '/web/teams');
  await button('Create team').first().click();
  await dialog.getByLabel('Team name').fill(name);
  await dialog.getByRole('button', { name: 'Create team' }).click();
  await card.getByRole('link', { name: 'Find a challenge' }).click();
  await expect(page).toHaveURL(/list\?team=\d+/);
  await page.getByRole('link', { name: 'Few-Shot Object Detection', exact: true }).click();
  await page.getByRole('link', { name: 'Participate', exact: true }).first().click();
  const choice = page.getByRole('combobox', { name: 'Participant team', exact: true });
  await expect(choice.locator('option:checked')).toHaveText(name);
  await button('Join challenge').click();
  await expect(dialog).toContainText(name);
  await expect(button('Confirm participation')).toBeDisabled();
  await button('Cancel').click();
  await expect(choice.locator('option:checked')).toHaveText(name);
  await button('Join challenge').click();
  await dialog.getByRole('checkbox').check();
  await button('Confirm participation').click();
  await expect(page).toHaveURL(/\/1\/submission$/);
  await button('Deregister team').click();
  await expect(dialog).toContainText(name);
  await button('Cancel').click();
  await page.reload();
  await button('Deregister team').click();
  await dialog.getByRole('button', { name: 'Deregister team' }).click();
  await expect(page).toHaveURL(/\/1\/participate$/);
  await expect(button('Join challenge')).toBeVisible();
  await page.goto('/web/teams');
  await card.getByRole('button', { name: 'Leave team' }).click();
  await dialog.getByRole('button', { name: 'Leave team' }).click();
  await expect(card).toHaveCount(0);
});
test('approval changes reach the participant, a prior submission locks approval', async ({
  page,
  browser,
}) => {
  const base = '/web/challenges/challenge-page/4/';
  await signIn(page, 'host', base + 'approval_team');
  const dialog = page.getByRole('dialog');
  const action = (name: string) => dialog.getByRole('button', { name });
  const review = (name: string) => page.getByRole('button', { name: 'Review ' + name }).click();
  await review('Northstar');
  await expect(action('Revoke approval')).toBeDisabled();
  await action('Cancel').click();
  await review('Riverbend');
  await action('Approve team').click();
  await expect(page.getByRole('status')).toContainText('approved');
  const member = await browser.newPage();
  try {
    await signIn(member, 'review_pending', base + 'submission');
    await expect(member.getByRole('button', { name: 'Deregister team' })).toBeEnabled();
    await expect(member.getByText(/pending approval/i)).toHaveCount(0);
  } finally {
    await review('Riverbend');
    await action('Revoke approval').click();
    await expect(page.getByRole('status')).toContainText('moved to pending');
  }
  await member.reload();
  await expect(member.locator('main')).toContainText(/awaiting|pending|waiting/i);
  await member.close();
});
