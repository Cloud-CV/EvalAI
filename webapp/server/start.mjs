import { randomBytes } from 'node:crypto';
import { createServer } from 'node:http';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import express from 'express';
import helmet from 'helmet';
import { createGateway } from './gateway.mjs';
import { createReporting } from './reporting.mjs';
import { backendURL } from './routes.mjs';
import { createSearchRoutes, indexable } from './seo.mjs';
import { createPublicReader } from './visitor.mjs';

const dev = process.argv.includes('--dev');
const container = process.argv.includes('--container');
if (dev && container) throw Error('Use the optimized web build in Docker.');
// React picks its build when it first loads, so settle the mode before importing it.
process.env.NODE_ENV ??= dev ? 'development' : 'production';
const { createRequestHandler } = await import('@react-router/express');
const { RouterContextProvider } = await import('react-router');
const port = Number(process.env.PORT || 5173);
const origin = process.env.WEB_ORIGIN || 'http://127.0.0.1:' + port;
const backend = process.env.DJANGO_URL || 'http://127.0.0.1:8011';
// Former domains, such as evalai.cloudcv.org, that should lead to the same page here.
const formerHosts = new Set((process.env.WEB_FORMER_HOSTS || '').split(',').filter(Boolean));
const secure = origin.startsWith('https://');
const target = backendURL(backend, container);
// Behind nginx, Django needs the visitor's address to limit each one separately.
// Without a proxy anyone could send this header, so it is ignored.
const behindProxy = process.env.WEB_BEHIND_PROXY === 'true';
function client(req) {
  const address = behindProxy && req.get('x-forwarded-for');
  return address ? { 'x-forwarded-for': address } : {};
}
const reporting = createReporting(process.env);
const read = createPublicReader({ target, secure });
const app = express();
const server = createServer(app);
app.disable('x-powered-by');
app.use((req, res, next) => {
  if (req.headers.host === new URL(origin).host) return next();
  if (formerHosts.has(req.headers.host) && ['GET', 'HEAD'].includes(req.method))
    return res.redirect(301, origin + (req.originalUrl.startsWith('/') ? req.originalUrl : '/'));
  return res.status(400).send('Use ' + origin);
});
app.use(
  helmet({
    contentSecurityPolicy: false,
    strictTransportSecurity: secure ? undefined : false,
    referrerPolicy: { policy: 'no-referrer' },
  }),
);
const gateway = createGateway({ backend, origin, container, client });
app.use(gateway);
app.use(createSearchRoutes({ origin, read, target, client }));

/** Render the page here, so that crawlers and link previews receive its content. */
function pages(load) {
  return createRequestHandler({
    build: load,
    mode: process.env.NODE_ENV,
    getLoadContext: async (req, res) => {
      const { visitor } = (await load()).entry.module;
      const context = new RouterContextProvider();
      const guest = !gateway.locals.signedIn(req);
      context.set(visitor, {
        origin,
        read: (path) => read(path, client(req)),
        guest,
        nonce: res.locals.nonce,
        reporting: reporting.settings,
      });
      return context;
    },
  });
}
function page(req, res, next) {
  const url = new URL(req.originalUrl, origin);
  if (!indexable(url.pathname, url.searchParams)) res.setHeader('X-Robots-Tag', 'noindex');
  res.setHeader('Cache-Control', 'no-store');
  next();
}
if (dev) {
  const { createServer: createVite } = await import('vite');
  const vite = await createVite({
    server: { middlewareMode: true, ws: { server } },
    appType: 'custom',
  });
  app.use(vite.middlewares);
  app.use(
    page,
    pages(() => vite.ssrLoadModule('virtual:react-router/server-build')),
  );
} else {
  const folder = resolve('build/client');
  const build = await import(pathToFileURL(resolve('build/server/index.js')).href);
  app.use((req, res, next) => {
    res.locals.nonce = randomBytes(16).toString('base64');
    next();
  });
  app.use(
    helmet.contentSecurityPolicy({
      directives: {
        defaultSrc: ["'self'"],
        scriptSrc: [
          "'self'",
          (req, res) => "'nonce-" + res.locals.nonce + "'",
          ...reporting.policy.script,
        ],
        ...(reporting.policy.worker.length ? { workerSrc: reporting.policy.worker } : {}),
        baseUri: ["'none'"],
        objectSrc: ["'none'"],
        frameAncestors: ["'none'"],
        imgSrc: ["'self'", 'data:', 'blob:', 'https:'],
        connectSrc: ["'self'", ...reporting.policy.connect],
        styleSrc: ["'self'", "'unsafe-inline'"],
        fontSrc: ["'self'", 'data:'],
        upgradeInsecureRequests: null,
      },
    }),
  );
  app.use('/assets', express.static(resolve(folder, 'assets'), { immutable: true, maxAge: '1y' }));
  // Hosts show the badge on their own websites.
  app.use('/powered-by-evalai.svg', (_req, res, next) => {
    res.set('Cross-Origin-Resource-Policy', 'cross-origin');
    next();
  });
  app.use(express.static(folder, { index: false, redirect: false }));
  const render = pages(async () => build);
  app.get('/{*path}', (req, res, next) => {
    if (!req.accepts('html') || req.path.startsWith('/assets/')) return res.sendStatus(404);
    page(req, res, () => render(req, res, next));
  });
}
server.listen(port, container ? '0.0.0.0' : '127.0.0.1', () =>
  console.log('EvalAI running at ' + origin),
);
