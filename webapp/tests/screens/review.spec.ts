import { mkdir, writeFile } from 'node:fs/promises';
import { type Page, test, expect } from '@playwright/test';
import { AxeBuilder } from '@axe-core/playwright';
import { policyFailures } from '../browser/policy';
import { signIn, exampleSplit } from '../browser/journeys';

const c = '/web/challenges/challenge-page/4/';
const guest = '/featured-challenges/4/';
const paths = {
  visitor: [
    '/',
    '/auth/login',
    '/auth/signup',
    '/auth/reset-password',
    '/contact',
    '/about',
    '/team',
    '/privacy-policy',
    '/get-involved',
    '/web/challenges/list',
    '/invalid-path',
    ...['overview', 'phases', 'participate', 'evaluation', 'leaderboard/SPLIT'].map(
      (x) => guest + x,
    ),
    '/migration',
    ...['models', 'staff', 'templates', 'messages', 'features'].map(
      (x) => '/migration?section=' + x,
    ),
  ],
  explorer: [
    '/web/dashboard',
    '/web/teams',
    '/web/challenge-host-teams',
    '/web/host-analytics',
    '/web/hosted-challenges',
    '/web/challenge-create',
    '/web/permission-denied',
    '/web/profile/update-profile',
    '/web/profile/auth-token',
    '/web/profile/change-password',
    '/web/profile/deactivate-account',
    '/web/challenges/challenge-page/1/participate',
    c + 'participate',
  ],
  participant_1: [
    '/web/challenges/list',
    '/web/teams',
    ...[
      'overview',
      'evaluation',
      'phases',
      'prizes',
      'sponsors',
      'discussions',
      'submission',
      'my-submission',
      'leaderboard/SPLIT',
    ].map((x) => c + x),
  ],
  review_pending: [c + 'submission'],
  participant_4: [
    '/web/challenges/challenge-page/3/submission',
    '/web/challenges/challenge-page/3/submission?method=cli',
    '/web/challenges/challenge-page/3/my-submission',
  ],
  host: [
    '/web/dashboard',
    '/web/host-analytics',
    '/web/hosted-challenges',
    '/web/challenge-host-teams',
    '/web/challenge-create',
    ...[
      'overview',
      'my-challenge-all-submission',
      'approval_team',
      'manage',
      ...[
        'runs',
        'announcements',
        'workers',
        'access',
        'phases',
        'submission',
        'evaluation',
        'leaderboard',
        'content',
        'activity',
      ].map((x) => 'manage?panel=' + x),
      'manage?panel=runs&tool=final',
      'manage?panel=runs&tool=rehearsal',
    ].map((x) => c + x),
  ],
};

async function checkLayout(page: Page, path: string, filename: string) {
  const results = [];
  for (const width of [1440, 820, 390, 320]) {
    await page.setViewportSize({ width, height: width >= 820 ? 940 : 844 });
    await page.evaluate(async () => {
      await document.fonts.ready;
      await new Promise<void>((done) =>
        requestAnimationFrame(() => requestAnimationFrame(() => done())),
      );
    });
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - window.innerWidth,
    );
    expect.soft(overflow, path + ' overflows at ' + width).toBeLessThanOrEqual(1);
    const check = width === 1440 || width === 390;
    const issues = check
      ? (
          await new AxeBuilder({ page })
            .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa'])
            .analyze()
        ).violations.map((v) => ({ id: v.id, targets: v.nodes.map((n) => n.target) }))
      : [];
    if (check) {
      await page.screenshot({
        path: filename + '-' + width + '.png',
        animations: 'disabled',
        fullPage: path === '/' || path === '/web/dashboard',
      });
      expect.soft(issues, path + ' at ' + width + 'px').toEqual([]);
    }
    results.push({ width, overflow, axe: check ? issues : null });
  }
  return results;
}

for (const [account, urls] of Object.entries(paths)) {
  test(account + ' layouts, page errors and accessibility', async ({ page }) => {
    const problems = await policyFailures(page);
    const folder = '.local/screens/' + account;
    await mkdir(folder, { recursive: true });
    if (account === 'visitor') {
      await page.goto('/');
      await page.getByRole('button', { name: 'Decline', exact: true }).click();
    } else await signIn(page, account);
    const split = await exampleSplit(page);
    page.on('pageerror', (e) => problems.push(e.name));
    page.on('response', (r) => {
      const url = new URL(r.url());
      if (r.status() >= 400 && url.pathname.startsWith('/api/'))
        problems.push(r.status() + ' ' + url.pathname);
    });
    const report: { path: string; slug: string; sizes: Awaited<ReturnType<typeof checkLayout>> }[] =
      [];
    for (const path of urls) {
      await test.step(path, async () => {
        const url = path.replace('SPLIT', split);
        const slug = path.replace(/[^0-9a-z]+/gi, '-').slice(1) || 'home';
        await page.setViewportSize({ width: 1440, height: 940 });
        await page.goto(url, { waitUntil: 'networkidle' });
        await expect(page.locator('main').first()).toBeVisible();
        await expect(page.locator('main .failure'), path + ' ' + problems.join(', ')).toHaveCount(
          0,
        );
        const sizes = await checkLayout(page, path, folder + '/' + slug);
        expect.soft(problems.splice(0), path).toEqual([]);
        report.push({ path, slug, sizes });
      });
    }
    await writeFile(folder + '/checks.json', JSON.stringify(report, null, 2) + '\n');
  });
}
