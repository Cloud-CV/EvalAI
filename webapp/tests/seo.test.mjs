import { afterEach, expect, test } from 'vitest';
import { createServer } from 'node:http';
import { once } from 'node:events';
import express from 'express';
import { createSearchRoutes, indexable, sitemap } from '../server/seo.mjs';
import { createPublicReader } from '../server/visitor.mjs';

const running = [];
async function listen(handler) {
  const s = createServer(handler).listen(0, '127.0.0.1');
  running.push(s);
  await once(s, 'listening');
  return 'http://127.0.0.1:' + s.address().port;
}
afterEach(() => {
  for (const s of running.splice(0)) s.close();
});
const json = (res, body, status = 200) => {
  res.writeHead(status, { 'content-type': 'application/json' });
  res.end(JSON.stringify(body));
};

test('only public pages and the unfiltered catalog are open to search engines', () => {
  const base = '/web/challenges/challenge-page/4';
  for (const path of [
    '/',
    '/about',
    '/team/',
    '/web/challenges/list',
    base,
    base + '/overview',
    base + '/leaderboard/7/error%20rate',
    '/featured-challenges/4/phases',
  ])
    expect(indexable(path), path).toBe(true);
  for (const path of [
    '/auth/login',
    '/web/dashboard',
    '/web/profile',
    '/no-such-page',
    base + '/participate',
    base + '/submission',
    base + '/manage',
    '/web/challenges/list.data',
  ])
    expect(indexable(path), path).toBe(false);
  const list = (query) => indexable('/web/challenges/list', new URLSearchParams(query));
  expect(list('page=3')).toBe(true);
  expect(list('page=3&sort=name')).toBe(false);
  expect(list('q=vision')).toBe(false);
});
test('the sitemap follows every catalog page and escapes its addresses', async () => {
  const backend = await listen((req, res) => {
    const second = req.url.endsWith('?page=2');
    json(res, {
      next: second ? null : 'http://django:8000/api/next/catalog/?page=2',
      results: second ? [{ id: 1 }] : [{ id: 3 }, { id: 2 }],
    });
  });
  const target = new URL(backend);
  const origin = 'https://web.example';
  const read = createPublicReader({ target });
  const site = await listen(express().use(createSearchRoutes({ origin, read, target })));
  const text = await (await fetch(site + '/sitemap.xml')).text();
  for (const id of [1, 2, 3])
    expect(text).toContain(
      '<loc>https://web.example/web/challenges/challenge-page/' + id + '/overview</loc>',
    );
  expect(await (await fetch(site + '/robots.txt')).text()).toContain(
    'Sitemap: https://web.example/sitemap.xml',
  );
  expect(sitemap('https://a.example/?x=1&y', [])).not.toMatch(/&y/);
});
test('an unavailable backend never publishes a partial sitemap', async () => {
  const target = new URL(await listen((req, res) => json(res, {}, 500)));
  const read = createPublicReader({ target });
  const site = await listen(
    express().use(createSearchRoutes({ origin: target.origin, read, target })),
  );
  const response = await fetch(site + '/sitemap.xml');
  expect(response.status).toBe(503);
  expect(response.headers.get('retry-after')).toBeTruthy();
});
test('old challenge links redirect, and a challenge without an image gets a card', async () => {
  const target = new URL(
    await listen((req, res) => {
      if (req.url === '/api/next/challenges/4/cover/') {
        res.writeHead(200, { 'content-type': 'image/png' });
        return res.end('image');
      }
      if (req.url === '/api/next/challenges/5/cover/') {
        res.writeHead(200, { 'content-type': 'text/html' });
        return res.end('<script>');
      }
      if (req.url === '/api/next/challenges/5/card/') {
        res.writeHead(200, { 'content-type': 'image/jpeg' });
        return res.end('card');
      }
      json(res, {}, 404);
    }),
  );
  const site = await listen(
    express().use(createSearchRoutes({ origin: target.origin, read: null, target })),
  );
  const get = (path) => fetch(site + path, { redirect: 'manual' });
  const moved = await get('/challenge/4/leaderboard/7?x=1');
  expect(moved.status).toBe(301);
  expect(moved.headers.get('location')).toBe('/web/challenges/challenge-page/4/leaderboard/7?x=1');
  const cover = await get('/covers/4');
  expect(cover.headers.get('content-type')).toBe('image/png');
  expect(await cover.text()).toBe('image');
  const card = await get('/covers/5');
  expect(card.headers.get('content-type')).toBe('image/jpeg');
  expect(await card.text()).toBe('card');
  for (const id of ['6', '4x']) expect((await get('/covers/' + id)).status).toBe(404);
});
test('server reads stay anonymous, share lists briefly and never cache a challenge or a failure', async () => {
  const seen = [];
  let status = 500;
  const target = new URL(
    await listen((req, res) => {
      seen.push(req.url);
      expect(req.headers.cookie).toBeUndefined();
      expect(req.headers.authorization).toBeUndefined();
      json(res, { results: [] }, status);
    }),
  );
  let now = 0;
  const read = createPublicReader({ target, now: () => now });
  const count = (path) => seen.filter((url) => url === '/api/' + path).length;
  expect((await read('next/catalog/')).status).toBe(500);
  status = 200;
  await Promise.all([read('next/catalog/'), read('next/catalog/')]);
  await read('next/catalog/');
  expect(count('next/catalog/')).toBe(2);
  now = 60_000;
  await read('next/catalog/');
  expect(count('next/catalog/')).toBe(3);
  await read('challenges/challenge/4/');
  await read('challenges/challenge/4/');
  expect(count('challenges/challenge/4/')).toBe(2);
  for (const path of ['admin/', 'auth/user/../../admin/', '//example.invalid/'])
    expect((await read(path)).status, path).toBe(404);
  expect(seen.some((url) => url.includes('admin'))).toBe(false);
});
