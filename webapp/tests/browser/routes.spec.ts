import { test, expect } from '@playwright/test';
import routes from '../../app/review/routes.json' with { type: 'json' };
import { signIn, exampleSplit } from './journeys';

// Assert a destination for every original state. R42 intentionally has no URL.
// The error response and the safe retry for R42 are exercised in recovery.spec.ts.
const titles: Record<number, string> = {
  1: 'Benchmark AI in the open.',
  2: 'Welcome back',
  3: 'Welcome back',
  4: 'Create an account',
  5: 'Verify your email',
  6: 'Recover your account',
  7: 'Choose a new password',
  8: 'Benchmark AI in the open.',
  9: 'Challenges',
  10: 'Dashboard',
  11: 'Participant teams',
  12: 'Hosted challenges',
  13: 'Host analytics',
  14: 'Host teams',
  15: 'Create a challenge',
  16: 'Challenges',
  17: 'Challenges',
  38: 'Host teams',
  39: 'Access restricted',
  41: 'Page not found',
  43: 'Privacy policy',
  44: 'About EvalAI',
  45: 'Our team',
  46: 'Get involved',
  47: 'Contact us',
  55: 'Invitation unavailable',
  56: 'Submission file',
};
const groups = [
  {
    user: '',
    ids: [
      1, 2, 3, 4, 5, 6, 7, 9, 16, 17, 18, 19, 20, 21, 22, 27, 28, 29, 31, 32, 41, 43, 44, 45, 46,
      47, 48, 49, 50, 51, 52, 53, 54, 55,
    ],
  },
  { user: 'participant_1', ids: [10, 11, 23, 24, 33, 34, 35, 36, 37, 39, 40, 56, 8] },
  { user: 'host', ids: [12, 13, 14, 15, 25, 26, 30, 38] },
];
const special: Record<number, string> = {
  5: '/auth/api/auth/registration/account-confirm-email/outdated-test-key',
  7: '/auth/api/password/reset/confirm/MQ/expired-test-token',
  8: '/auth/logout',
  55: '/accept-invitation/expired-sample-invite',
  56: '/web/submission-files?bucket=local',
};
for (const { user, ids } of groups) {
  test(
    'legacy addresses render the expected screen for ' + (user || 'guests'),
    async ({ page }) => {
      test.setTimeout(90000);
      const errors: string[] = [];
      page.on('pageerror', (e) => errors.push(e.name));
      if (user) await signIn(page, user);
      else {
        await page.goto('/');
        await page.getByRole('button', { name: 'Decline', exact: true }).click();
      }
      const split = await exampleSplit(page);
      for (const id of ids) {
        const r = routes[id - 1];
        await test.step(r.id + ' ' + r.title, async () => {
          await page.goto(special[id] || r.to!.replace(':phaseSplitId', split));
          const heading = titles[id] ?? (id >= 33 && id <= 40 ? 'Profile' : 'Urban Scene Parsing');
          await expect(page.locator('h1')).toHaveText(heading);
          await expect(page.locator('main .loading')).toHaveCount(0);
          await expect(page.getByRole('heading', { name: 'This tab is unavailable' })).toHaveCount(
            0,
          );
          if ([9, 16].includes(id)) await expect(page).toHaveURL(/web\/challenges\/list$/);
          if ([31, 32, 54].includes(id))
            await expect(
              page.getByRole('combobox', { name: 'Data split' }).locator('option:checked'),
            ).toHaveText('Residential');
          if (id === 5) {
            await page.getByRole('button', { name: 'Verify email', exact: true }).click();
            await expect(page.getByRole('alert')).toContainText('expired');
          }
          if (id === 36) await expect(page.getByRole('dialog')).toBeVisible();
          if (id === 38) await expect(page).toHaveURL(/web\/challenge-host-teams$/);
          if (id === 56) await expect(page.getByRole('alert')).toContainText('incomplete');
          if (![5, 55, 56].includes(id)) await expect(page.locator('main .failure')).toHaveCount(0);
          expect(errors).toEqual([]);
        });
      }
    },
  );
}
test('the legacy URL inventory and direct visits have the same coverage', () => {
  expect([...groups.flatMap((g) => g.ids), 42].sort((a, b) => a - b)).toEqual(
    routes.map((r) => Number(r.id.slice(1))),
  );
});
