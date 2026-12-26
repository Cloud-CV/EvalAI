import { expect, test } from 'vitest';
import { filterSecrets, filterStrings } from '../app/lib/url-secrets';
import { createReporting } from '../server/reporting.mjs';

const dsn = 'https://publickey@reports.example.test/42';

test('nothing is sent or allowed until a service is configured', () => {
  expect(createReporting({})).toEqual({
    settings: {},
    policy: { script: [], connect: [], worker: [] },
  });
});

test('each service opens only the addresses it needs', () => {
  const errors = createReporting({ WEB_SENTRY_DSN: dsn, WEB_ENVIRONMENT: 'staging' });
  expect(errors.settings).toEqual({ errors: { dsn, environment: 'staging', traces: 0 } });
  expect(errors.policy.connect).toEqual(['https://reports.example.test']);
  expect(errors.policy.script).toEqual([]);
  const visits = createReporting({ WEB_ANALYTICS_ID: 'G-ABC1234567' });
  expect(visits.settings).toEqual({ analytics: 'G-ABC1234567' });
  expect(visits.policy.script).toEqual(['https://www.googletagmanager.com']);
  expect(visits.policy.worker).toEqual([]);
});

test('a wrong setting stops the server instead of quietly reporting nothing', () => {
  for (const env of [
    { WEB_SENTRY_DSN: 'https://reports.example.test/42' },
    { WEB_SENTRY_DSN: 'https://public:secret@reports.example.test/42' },
    { WEB_SENTRY_DSN: 'http://publickey@reports.example.test/42' },
    { WEB_SENTRY_DSN: dsn, WEB_SENTRY_TRACES: '10' },
    { WEB_SENTRY_DSN: dsn, WEB_SENTRY_TRACES: 'all' },
    { WEB_ANALYTICS_ID: 'UA-45466017-2' },
    { WEB_ANALYTICS_ID: "G-ABC123' https://example.test" },
  ])
    expect(() => createReporting(env), JSON.stringify(env)).toThrow(/^WEB_/);
});

test('verification, reset and invitation secrets are removed in every form an address takes', () => {
  const cases = {
    'https://eval.ai/auth/api/auth/registration/account-confirm-email/Mg:1abc:xyz?next=1':
      'https://eval.ai/auth/api/auth/registration/account-confirm-email/[Filtered]?next=1',
    '/auth/api/password/reset/confirm/MjQ/abc-123def/':
      '/auth/api/password/reset/confirm/[Filtered]/[Filtered]/',
    '/accept-invitation/s3cret': '/accept-invitation/[Filtered]',
    '/api/challenges/s3cret/accept-invitation/': '/api/challenges/[Filtered]/accept-invitation/',

    '/auth/login?next=%2Faccept-invitation%2Fs3cret%3Fa':
      '/auth/login?next=%2Faccept-invitation%2F[Filtered]%3Fa',
    '/%61ccept-invitation/s3cret': '/%61ccept-invitation/[Filtered]',
    '/web/challenges/challenge-page/4/overview': '/web/challenges/challenge-page/4/overview',
  };
  for (const [address, safe] of Object.entries(cases)) expect(filterSecrets(address)).toBe(safe);
  const loop = { url: '/accept-invitation/s3cret', spans: [{ data: ['/accept-invitation/x'] }] };
  loop.self = loop;
  filterStrings(loop);
  expect(loop.url).toBe('/accept-invitation/[Filtered]');
  expect(loop.spans[0].data[0]).toBe('/accept-invitation/[Filtered]');
});
