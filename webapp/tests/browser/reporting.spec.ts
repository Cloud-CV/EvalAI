import { once } from 'node:events';
import { createServer, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { spawn, type ChildProcess } from 'node:child_process';
import { gunzipSync, inflateSync } from 'node:zlib';
import { test, expect, type Page } from '@playwright/test';
import { policyFailures } from './policy';

// Error reports and visit counts are off in every local installation. This suite starts the
// built site a second time with both on, and answers for the outside services itself.
const reports = 'https://reports.example.test';
const google = 'https://www.googletagmanager.com';
let backend: Server, site: ChildProcess, origin: string;

const listening = async (server: Server) => {
  await once(server.listen(0, '127.0.0.1'), 'listening');
  return (server.address() as AddressInfo).port;
};
test.beforeAll(async () => {
  backend = createServer((_, res) => {
    res.writeHead(404, { 'content-type': 'application/json' });
    res.end('{"error":"Not found"}');
  });
  const django = await listening(backend);
  const spare = createServer();
  const port = await listening(spare);
  spare.close();
  origin = 'http://127.0.0.1:' + port;
  site = spawn(process.execPath, ['server/start.mjs'], {
    env: {
      PATH: process.env.PATH,
      NODE_ENV: 'production',
      PORT: String(port),
      WEB_ORIGIN: origin,
      DJANGO_URL: 'http://127.0.0.1:' + django,
      WEB_SENTRY_DSN: 'https://publickey@reports.example.test/42',
      WEB_SENTRY_TRACES: '1',
      WEB_ENVIRONMENT: 'browser-test',
      WEB_ANALYTICS_ID: 'G-TEST123456',
    },
    stdio: 'ignore',
  });
  await expect
    .poll(
      () =>
        fetch(origin + '/about').then(
          (r) => r.status,
          () => 0,
        ),
      { timeout: 20_000 },
    )
    .toBe(200);
});
test.afterAll(() => {
  site?.kill();
  backend?.close();
});

/** Keep everything the page sends to another site, in readable form. */
async function outside(page: Page) {
  const sent: { url: string; body: string }[] = [];
  await page.route(
    (url) => url.origin !== origin && url.protocol.startsWith('http'),
    async (route) => {
      const raw = route.request().postDataBuffer() ?? Buffer.alloc(0);
      let body = raw.toString();
      for (const open of [gunzipSync, inflateSync])
        try {
          body = open(raw).toString();
        } catch {
          /* It was not compressed this way. */
        }
      sent.push({ url: route.request().url(), body });
      await route.fulfill({
        status: 200,
        headers: { 'access-control-allow-origin': '*' },
        contentType: route.request().url().startsWith(google)
          ? 'text/javascript'
          : 'application/json',
        body: route.request().url().startsWith(google) ? '' : '{}',
      });
    },
  );
  return sent;
}
const visits = (page: Page) =>
  page.evaluate(() =>
    ((window as unknown as { dataLayer?: IArguments[] }).dataLayer ?? [])
      .map((entry) => [...entry])
      .filter((entry) => entry[1] === 'page_view')
      .map((entry) => entry[2].page_location),
  );

test('visits are counted only after consent, without queries or invitation keys', async ({
  page,
}) => {
  const failures = await policyFailures(page);
  const sent = await outside(page);
  const tags = () => sent.filter((r) => r.url.startsWith(google));
  await page.goto(origin + '/about?q=private-search');
  await expect(page.getByRole('button', { name: 'Accept', exact: true })).toBeVisible();
  expect(tags()).toHaveLength(0);
  await page.getByRole('button', { name: 'Accept', exact: true }).click();
  await expect.poll(() => tags().length).toBe(1);
  expect(await visits(page)).toEqual([origin + '/about']);
  await page.getByRole('contentinfo').getByRole('link', { name: 'Privacy' }).first().click();
  await expect(page).toHaveURL(/privacy-policy/);
  await expect.poll(() => visits(page)).toEqual([origin + '/about', origin + '/privacy-policy']);
  await page.getByRole('button', { name: 'Change preferences' }).click();
  await page.getByRole('button', { name: 'Decline', exact: true }).click();
  expect(
    await page.evaluate(
      () => (window as unknown as Record<string, unknown>)['ga-disable-G-TEST123456'],
    ),
  ).toBe(true);
  await page.goto(origin + '/about');
  await expect(page.getByRole('heading', { level: 1 })).toBeVisible();
  expect(tags()).toHaveLength(1);
  await page.evaluate(() => localStorage.setItem('evalai.cookies.v1', 'Accepted'));
  await page.goto(origin + '/accept-invitation/s3cretkey');
  await expect(page.getByRole('heading', { level: 1 })).toBeVisible();
  expect(tags()).toHaveLength(1);
  expect(failures).toEqual([]);
});

test('errors are reported under a route name and without the secrets in an address', async ({
  page,
}) => {
  const failures = await policyFailures(page);
  const sent = await outside(page);
  const received = () => sent.filter((r) => r.url.startsWith(reports)).map((r) => r.body);
  const fail = (text: string) =>
    page.evaluate((message) => {
      setTimeout(() => {
        throw new Error(message);
      });
    }, text);
  await page.goto(origin + '/about');
  await fail('A test error on About');
  const about = () => received().find((body) => body.includes('A test error on About'));
  await expect.poll(about).toBeTruthy();
  expect(about()).toContain('"environment":"browser-test"');
  expect(about()).toContain('"transaction":"about"');
  // The replay of the session around the error passes the page policy too.
  await expect
    .poll(() => received().some((body) => body.includes('replay_recording')), { timeout: 15_000 })
    .toBe(true);

  sent.length = 0;
  await page.goto(origin + '/accept-invitation/s3cretkey');
  await fail('A test error with /accept-invitation/s3cretkey');
  await expect
    .poll(() => received().find((body) => body.includes('A test error with')))
    .toContain('/accept-invitation/[Filtered]');
  // The trace of the page load follows once the page settles.
  await expect
    .poll(() => received().some((body) => body.includes('"type":"span"')), {
      timeout: 15_000,
    })
    .toBe(true);
  // A 404 from Django is shown to the visitor, not reported.
  expect(received().join()).not.toContain('Not found');
  expect(received().join()).not.toContain('s3cretkey');
  expect(received().join()).not.toContain('replay_recording');
  expect(failures).toEqual([]);
});
