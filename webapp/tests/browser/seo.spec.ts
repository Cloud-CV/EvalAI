import { expect, test } from '@playwright/test';
import { signIn } from './journeys';
import { policyFailures } from './policy';
const base = '/web/challenges/challenge-page/4';

test('public pages arrive with their content, one preferred address and a description', async ({
  request,
}) => {
  const titles = new Set<string>();
  for (const [path, text, canonical] of [
    ['/', 'Urban Scene Parsing', '/'],
    ['/about', 'About EvalAI', '/about'],
    ['/team', 'Our team', '/team'],
    ['/web/challenges/list', 'Urban Scene Parsing', '/web/challenges/list'],
    [base, 'Challenge overview', base + '/overview'],
    [base + '/evaluation', 'Submission guidelines', base + '/evaluation'],
    [base + '/phases', 'Development', base + '/phases'],
    [base + '/leaderboard', 'Northstar', base + '/leaderboard'],
  ]) {
    const response = await request.get(path);
    expect(response.status(), path).toBe(200);
    expect(response.headers()['x-robots-tag'], path).toBeUndefined();
    const html = await response.text();
    expect(html.split('<body>')[1].split('<script')[0], path).toContain(text);
    expect(html, path).toMatch(
      new RegExp('rel="canonical" href="https?://[^/"]+' + canonical + '"'),
    );
    expect(html, path).toMatch(/name="description" content="[^"]{20,}"/);
    titles.add(html.match(/<title>(.+?)<\/title>/)![1]);
  }
  expect(titles.size).toBe(8);
  const featured = await (await request.get('/featured-challenges/4/overview')).text();
  expect(featured).toMatch(
    new RegExp('rel="canonical" href="https?://[^/"]+' + base + '/overview"'),
  );
});
test('a link preview shows EvalAI, or only the challenge that the link opens', async ({
  request,
}) => {
  const preview = async (path: string) => {
    const html = await (await request.get(path)).text();
    const tags = html.matchAll(/<meta (?:property|name)="([^"]+)" content="([^"]*)"/g);
    return Object.fromEntries([...tags].map((tag) => [tag[1], tag[2]]));
  };
  const home = await preview('/');
  expect(home['og:image']).toMatch(/^https?:\/\/[^/]+\/link-preview\.jpg$/);
  const picture = async (address: string) => {
    const image = await request.get(new URL(address).pathname);
    expect(image.headers()['content-type'], address).toMatch(/^image\/(jpeg|png|webp)$/);
    return image.body();
  };
  const ours = await picture(home['og:image']);
  // Tabs that need an account still say which challenge the link is about.
  for (const tab of ['', '/overview', '/participate', '/submission', '/my-submission', '/manage']) {
    const card = await preview(base + tab);
    expect(card['og:title'], tab).toMatch(/^Urban Scene Parsing/);
    expect(card['og:description'], tab).toBe(
      'Label roads, vehicles and pedestrians in street photos.',
    );
    expect(card['og:image'], tab).toMatch(/\/covers\/4$/);
  }
  expect((await picture((await preview(base))['og:image'])).equals(ours)).toBe(false);
});
test('missing pages return 404, private pages stay out of search, and old addresses redirect', async ({
  request,
}) => {
  for (const path of [
    '/no-such-page',
    '/migration',
    base + '/no-such-tab',
    base + '/leaderboard/999999',
    '/web/challenges/challenge-page/999999/overview',
  ])
    expect((await request.get(path)).status(), path).toBe(404);
  for (const path of ['/auth/login', '/web/dashboard', base + '/submission']) {
    const response = await request.get(path);
    expect(response.headers()['x-robots-tag'], path).toBe('noindex');
    // A form must not be usable before its script can keep it out of the address.
    expect(await response.text(), path).not.toMatch(/<form|type="password"/);
  }
  for (const [path, to] of [
    ['/web', '/web/challenges/list'],
    ['/challenge/4/overview', base + '/overview'],
  ]) {
    const response = await request.get(path, { maxRedirects: 0 });
    expect(response.status(), path).toBe(301);
    expect(response.headers().location, path).toBe(to);
  }
  const map = await (await request.get('/sitemap.xml')).text();
  expect(map).toContain(base + '/overview</loc>');
});
test('the rendered page becomes interactive without errors, and guests keep the shared address', async ({
  page,
}) => {
  const errors = await policyFailures(page);
  page.on('pageerror', (e) => errors.push(e.message));
  page.on('console', (m) => {
    if (m.type() === 'error') errors.push(m.text());
  });
  await page.goto('/');
  await page.getByRole('button', { name: 'Decline', exact: true }).click();
  await page.getByRole('link', { name: 'Urban Scene Parsing', exact: true }).click();
  await expect(page).toHaveURL(new RegExp(base + '/overview$'));
  await expect(page.locator('link[rel=canonical]')).toHaveCount(1);
  await expect(page.locator('link[rel=canonical]')).toHaveAttribute(
    'href',
    new RegExp(base + '/overview$'),
  );
  for (const path of ['/team', '/web/challenges/list', base + '/leaderboard', base + '/overview']) {
    await page.goto(path);
    await expect(page.locator('h1')).toHaveCount(1);
    await expect(page.locator('main .loading')).toHaveCount(0);
  }
  expect(errors).toEqual([]);
});
test('a signed-in page never contains account data or the guest view', async ({ page }) => {
  await signIn(page, 'participant_1', base + '/overview');
  await expect(page.getByRole('link', { name: 'Submit results' })).toBeVisible();
  const html = await (await page.reload())!.text();
  expect(html).not.toMatch(/participant_1|Sign in to participate|Urban Scene Parsing/);
  await expect(page.getByRole('link', { name: 'Submit results' })).toBeVisible();
});
