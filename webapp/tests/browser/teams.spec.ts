import { test, expect } from '@playwright/test';
import { signIn } from './journeys';
for (const [area, heading] of [
  ['teams', 'Participant teams'],
  ['challenge-host-teams', 'Host teams'],
]) {
  test(heading + ' can be created, renamed, and left explicitly', async ({ page }) => {
    const name = 'Workbench ' + Date.now();
    await signIn(page, 'explorer', '/web/' + area);
    const dialog = page.getByRole('dialog');
    await page.getByRole('button', { name: 'Create team' }).first().click();
    await dialog.getByLabel('Team name').fill(name);
    await dialog.getByRole('button', { name: 'Create team' }).click();
    const card = page.locator('article').filter({ hasText: name });
    await expect(card).toBeVisible();
    await card.getByRole('button', { name: 'Edit' }).click();
    await expect(dialog.getByRole('button', { name: 'Save changes' })).toBeDisabled();
    await dialog.getByLabel('Team name').fill('    ');
    await expect(dialog.getByRole('button', { name: 'Save changes' })).toBeDisabled();
    await dialog.getByLabel('Team name').fill(name + ' II');
    await dialog.getByLabel('Team URL (optional)').fill('https://example.test/team');
    await dialog.getByRole('button', { name: 'Save changes' }).click();
    await expect(card).toContainText(name + ' II');
    await expect(card.getByRole('link', { name: 'Team website' })).toHaveAttribute(
      'href',
      'https://example.test/team',
    );
    await expect(card).toContainText(/Team ID\s*\d+/);
    await card.getByRole('button', { name: 'Invite' }).click();
    await dialog.getByRole('button', { name: 'Close dialog' }).click();
    await card.getByRole('button', { name: 'Invite' }).click();
    await dialog.getByLabel('Email').fill('explorer@example.com');
    await dialog.getByRole('button', { name: 'Add member' }).click();
    await expect(dialog.getByRole('alert')).toContainText('already part');
    await dialog.getByRole('button', { name: 'Close dialog' }).click();
    await card.getByRole('button', { name: 'Leave team' }).click();
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    await expect(card).toBeVisible();
    await card.getByRole('button', { name: 'Leave team' }).click();
    await dialog.getByRole('button', { name: 'Leave team' }).click();
    await expect(card).toHaveCount(0);
  });
}
