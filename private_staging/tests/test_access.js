'use strict';

const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { test } = require('node:test');
const { runInNewContext } = require('node:vm');

const script = readFileSync(require.resolve('../docker/access.js'), 'utf8');

async function page(signedIn, responses) {
  const calls = [];
  const status = {};
  const forms = ['login', 'logout'].map(id => ({
    id,
    hidden: true,
    reset() {},
    querySelector: () => ({}),
    addEventListener(event, handler) {
      this.submit = () => handler({ currentTarget: this, preventDefault() {} });
    },
  }));
  runInNewContext(script, {
    document: { forms, getElementById: () => status, querySelector: () => ({}) },
    FormData: class extends URLSearchParams { constructor() { super(); } },
    URLSearchParams,
    async fetch(path, options) {
      calls.push([path, options.headers?.['X-CSRFToken']]);
      const result = calls.length === 1 ? { signedIn, csrf: 'first' } : responses.shift();
      if (typeof result === 'number') return { status: result };
      return { ok: true, json: async () => result };
    },
  });
  await new Promise(resolve => setImmediate(resolve));
  return { login: forms[0], logout: forms[1], status, calls };
}

for (const operation of ['login', 'logout']) {
  test(operation + ' refreshes a rejected token without automatically resubmitting', async () => {
    const signedIn = operation === 'logout';
    const ui = await page(signedIn, [
      403, { signedIn, csrf: 'rotated' }, 204, { signedIn: !signedIn, csrf: 'final' },
    ]);
    await ui[operation].submit();
    assert.deepEqual(ui.calls.slice(1), [
      ['/access/' + operation, 'first'], ['/access/session', undefined],
    ]);
    await ui[operation].submit();
    assert.deepEqual(ui.calls[3], ['/access/' + operation, 'rotated']);
    assert.equal(ui[operation].hidden, true);
  });
}

test('a sign-in from a different tab replaces the stale login form', async () => {
  const ui = await page(false, [403, { signedIn: true, csrf: 'rotated' }]);
  await ui.login.submit();
  assert.equal(ui.login.hidden, true);
  assert.equal(ui.logout.hidden, false);
  assert.equal(ui.calls.length, 3);
});

test('logout retries a cache failure directly', async () => {
  const ui = await page(true, [503, 204, { signedIn: false, csrf: 'final' }]);
  await ui.logout.submit();
  assert.match(ui.status.textContent, /try again/);
  await ui.logout.submit();
  assert.deepEqual(ui.calls.slice(1, 3), [
    ['/access/logout', 'first'], ['/access/logout', 'first'],
  ]);
  assert.equal(ui.logout.hidden, true);
});

test('recovers from failed display after login without reposting credentials', async () => {
  const ui = await page(false, [204, 503, { signedIn: true, csrf: 'rotated' }]);
  await ui.login.submit();
  await ui.login.submit();
  assert.equal(ui.logout.hidden, false);
  assert.deepEqual(ui.calls.map(([path]) => path), [
    '/access/session', '/access/login', '/access/session', '/access/session',
  ]);
});
