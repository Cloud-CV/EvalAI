import { test, expect, afterEach } from 'vitest';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { createGateway } from '../server/gateway.mjs';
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

test('a Django login creates a private session and logout stops forwarding the token', async () => {
  const backend = await listen((req, res) => {
    res.setHeader('Content-Type', 'application/json');
    if (req.url === '/api/auth/login/') return res.end(JSON.stringify({ token: 'django-key' }));
    if (req.headers.authorization === 'Token django-key')
      return res.end(JSON.stringify({ pk: 7, username: 'Ada' }));
    res.writeHead(401);
    res.end('{}');
  });
  const site = await listen(createGateway({ backend }));
  const headers = { origin: site, 'x-evalai-request': 'web', 'content-type': 'application/json' };
  const result = await fetch(site + '/api/auth/login/', { method: 'POST', headers, body: '{}' });
  expect(result.status).toBe(200);
  expect(await result.text()).not.toContain('django-key');
  const cookie = result.headers.get('set-cookie');
  expect(cookie).toMatch(/HttpOnly/);
  expect(cookie).toMatch(/SameSite=Strict/);
  expect(cookie).not.toContain('django-key');
  headers.cookie = cookie.split(';')[0];
  const read = () => fetch(site + '/api/auth/user/', { headers });
  expect(await (await read()).json()).toMatchObject({ username: 'Ada' });
  expect((await fetch(site + '/api/auth/logout/', { method: 'POST', headers })).ok).toBe(true);
  expect((await read()).status).toBe(401);
});
test('only same-origin session actions reach the configured backend', async () => {
  let count = 0;
  const backend = await listen((req, res) => {
    count++;
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end('{}');
  });
  const site = await listen(createGateway({ backend }));
  const headers = { 'x-evalai-request': 'web', origin: site };
  const post = (path, headers) => fetch(site + path, { method: 'POST', headers });
  expect(
    (await post('/api/auth/login/', { ...headers, origin: 'https://unrelated.invalid' })).status,
  ).toEqual(403);
  expect((await post('/api/auth/login/', { origin: site })).status).toEqual(403);
  expect((await post('/api/auth/login', headers)).status).toEqual(404);
  expect((await post('/api/admin/', headers)).status).toEqual(404);
  expect(count).toEqual(0);
});
test('file responses stream only from authorized download routes, and empty Django success responses stay successful', async () => {
  const backend = await listen((req, res) => {
    if (req.url === '/api/next/verified/') {
      res.writeHead(200, { 'content-length': '0' });
      res.end();
      return;
    }
    res.writeHead(200, {
      'content-type': 'application/octet-stream',
      'content-disposition': 'attachment; filename="submission-3-input_file.txt"',
    });
    res.end('predictions');
  });
  const site = await listen(createGateway({ backend }));
  const headers = { 'x-evalai-request': 'web', origin: site };
  expect((await fetch(site + '/api/next/verified/', { headers })).status).toBe(204);
  expect((await fetch(site + '/api/health/', { headers })).status).toBe(502);
  const response = await fetch(site + '/api/next/challenges/1/entries/3/files/input_file/', {
    headers,
  });
  expect(response.headers.get('content-disposition')).toMatch(/attachment/);
  expect(await response.text()).toBe('predictions');
});
test('refreshing a CLI token requires an intentional POST from this site', async () => {
  const backend = await listen((req, res) => {
    res.writeHead(req.method === 'GET' ? 200 : 400, { 'content-type': 'application/json' });
    res.end('{"token":"private-refreshed-key"}');
  });
  const site = await listen(createGateway({ backend })),
    url = site + '/api/accounts/user/refresh_auth_token';
  const headers = { 'x-evalai-request': 'web', origin: site };
  expect((await fetch(url, { headers })).status).toBe(405);
  const response = await fetch(url, { method: 'POST', headers });
  expect(response.status).toBe(200);
  expect(await response.text()).not.toContain('private-refreshed-key');
});
test('the gateway only allows web routes with their declared methods and content types', async () => {
  let reached = 0;
  const backend = await listen((req, res) => {
    reached++;
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end('{}');
  });
  const site = await listen(createGateway({ backend }));
  const headers = { origin: site, 'x-evalai-request': 'web' };
  for (const [path, method, status] of [
    ['/api/jobs/not-a-web-endpoint/', 'GET', 404],
    ['/api/next/challenges/2/schedule/', 'DELETE', 405],
    ['/api/auth/login/', 'GET', 405],
    ['/api/challenges/challenge/4/', 'DELETE', 405],
    ['/api/auth/user/', 'PUT', 405],
    ['/api/next/index/?format=html', 'GET', 400],
  ]) {
    expect((await fetch(site + path, { method, headers })).status, path).toBe(status);
  }
  expect(
    (await fetch(site + '/api/auth/login/', { method: 'POST', headers, body: 'text' })).status,
  ).toBe(415);
  expect((await fetch(site + '/api/auth/session/', { headers })).status).toBe(200);
  expect(reached).toBe(0);
});
test('upstream connections use HTTPS or loopback with a fixed target', () => {
  expect(() => createGateway({ backend: 'http://example.invalid' })).toThrow();
  expect(() => createGateway({ backend: 'https://example.invalid/some-path' })).toThrow();
  expect(() =>
    createGateway({ backend: 'http://127.0.0.1', origin: 'http://example.invalid' }),
  ).toThrow();
});
test('an expired opaque session cannot forward credentials', async () => {
  let now = 0;
  const backend = await listen((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(req.url === '/api/auth/login/' ? '{"token":"temporary-test"}' : '{"ok":true}');
  });
  const site = await listen(createGateway({ backend, now: () => now }));
  const headers = { origin: site, 'x-evalai-request': 'web' };
  const response = await fetch(site + '/api/auth/login/', { method: 'POST', headers });
  headers.cookie = response.headers.get('set-cookie').split(';')[0];
  expect(await (await fetch(site + '/api/auth/session/', { headers })).json()).toEqual({
    ok: true,
  });
  now = 9 * 60 * 60 * 1000;
  expect(await (await fetch(site + '/api/auth/session/', { headers })).json()).toBeNull();
  expect((await fetch(site + '/api/auth/user/', { headers })).status).toBe(401);
});
test('a read with a disconnected upstream is attempted only once more, without replaying writes', async () => {
  const attempts = new Map();
  const backend = await listen((req, res) => {
    const n = (attempts.get(req.url) || 0) + 1;
    attempts.set(req.url, n);
    if (req.url === '/api/next/hosted/') {
      res.writeHead(500);
      return res.end('unavailable');
    }
    if (req.url === '/api/challenges/challenge/4/' && n === 2) {
      res.writeHead(200, { 'content-type': 'application/json' });
      return res.end('{"id":4}');
    }
    req.socket.destroy();
  });
  const site = await listen(createGateway({ backend }));
  const headers = { 'x-evalai-request': 'web', origin: site };
  const attempt = async (path, method, count, status) => {
    const response = await fetch(site + path, { method, headers });
    expect(response.status, path).toBe(status);
    expect(attempts.get(path), path).toBe(count);
    return response.json();
  };
  await attempt('/api/auth/login/', 'POST', 1, 502);
  await attempt('/api/accounts/user/refresh_auth_token', 'POST', 1, 502);
  await attempt('/api/accounts/user/get_auth_token', 'GET', 1, 502);
  await attempt('/api/next/hosted/', 'GET', 1, 502);
  expect(await attempt('/api/challenges/challenge/4/', 'GET', 2, 200)).toEqual({ id: 4 });
  await attempt('/api/next/catalog/', 'GET', 2, 502);
});
test('Django learns the address of each visitor only from a trusted proxy', async () => {
  const seen = [];
  const backend = await listen((req, res) => {
    seen.push(req.headers['x-forwarded-for']);
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end('{}');
  });
  const headers = { 'x-evalai-request': 'web', 'x-forwarded-for': '203.0.113.7, 10.0.0.4' };
  const client = (req) => ({ 'x-forwarded-for': req.get('x-forwarded-for') });
  await fetch((await listen(createGateway({ backend, client }))) + '/api/web/team/', { headers });
  await fetch((await listen(createGateway({ backend }))) + '/api/web/team/', { headers });
  const read = createPublicReader({ target: new URL(backend) });
  await read('challenges/challenge/4/', { 'x-forwarded-for': '203.0.113.8' });
  await read('challenges/challenge/4/');
  expect(seen).toEqual(['203.0.113.7, 10.0.0.4', undefined, '203.0.113.8', undefined]);
});
