/**
 * Optional error reports and visit counts. Nothing loads or connects unless it is configured,
 * and the page policy opens only the addresses that the configured service needs.
 */
export function createReporting(env) {
  const settings = {};
  const policy = { script: [], connect: [], worker: [] };
  if (env.WEB_SENTRY_DSN) {
    const dsn = new URL(env.WEB_SENTRY_DSN);
    const traces = Number(env.WEB_SENTRY_TRACES || 0);
    if (dsn.protocol !== 'https:' || !dsn.username || dsn.password)
      throw Error('WEB_SENTRY_DSN must be the public DSN of a Sentry project.');
    if (!(traces >= 0 && traces <= 1)) throw Error('WEB_SENTRY_TRACES must be from 0 to 1.');
    settings.errors = {
      dsn: dsn.href,
      environment: env.WEB_ENVIRONMENT || 'production',
      ...(env.WEB_RELEASE ? { release: env.WEB_RELEASE } : {}),
      traces,
    };
    policy.connect.push(dsn.origin);
    // Sentry compresses a session replay in a worker made from a blob.
    policy.worker.push("'self'", 'blob:');
  }
  if (env.WEB_ANALYTICS_ID) {
    if (!/^G-[A-Z0-9]{4,20}$/.test(env.WEB_ANALYTICS_ID))
      throw Error(
        'WEB_ANALYTICS_ID must be a Google Analytics 4 measurement ID, such as G-ABC123.',
      );
    settings.analytics = env.WEB_ANALYTICS_ID;
    policy.script.push('https://www.googletagmanager.com');
    policy.connect.push(
      'https://*.google-analytics.com',
      'https://*.analytics.google.com',
      'https://*.googletagmanager.com',
    );
  }
  return { settings, policy };
}
