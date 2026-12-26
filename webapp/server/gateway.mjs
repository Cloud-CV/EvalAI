import { backendURL, originURL, validateRoute } from './routes.mjs';
import { randomBytes } from 'node:crypto';
import { parseCookie, stringifySetCookie } from 'cookie';
import express from 'express';
import { Readable } from 'node:stream';
import { pipeline } from 'node:stream/promises';

const lifetime = 8 * 60 * 60;
const maxSessions = 4096;
const cover = /^\/api\/next\/challenges\/\d+\/cover\/$/;
const login = '/api/auth/login/';
const logout = '/api/auth/logout/';

// An upstream process can close an idle connection while it is being
// reused. Retry once before any response arrives, and only for safe reads.
// Token endpoints can rotate or issue credentials even on upstream GETs.
const safeRead =
  /^\/api\/(?:next\/|challenges\/(?:challenge\/|featured\/)|web\/team\/|auth\/(?:session|user)\/|analytics\/|jobs\/|health\/)/;
const disconnected = new Set(['UND_ERR_SOCKET', 'ECONNRESET', 'EPIPE']);
async function forward(url, options, canRetry) {
  try {
    return await fetch(url, options);
  } catch (error) {
    if (!canRetry || options.signal.aborted || !disconnected.has(error.cause?.code)) throw error;
    return fetch(url, options);
  }
}

export function createGateway({
  backend,
  origin,
  container = false,
  client: address = () => ({}),
  now = Date.now,
}) {
  const target = backendURL(backend, container);
  if (origin) origin = originURL(origin).origin;
  const app = express();
  app.disable('x-powered-by');
  const sessions = new Map();
  const secure = origin?.startsWith('https://') ?? false;
  const name = secure ? '__Host-evalai' : 'evalai_web';
  function setCookie(res, value, maxAge) {
    res.setHeader(
      'Set-Cookie',
      stringifySetCookie({
        name,
        value,
        httpOnly: true,
        secure,
        path: '/',
        sameSite: 'strict',
        maxAge,
      }),
    );
  }
  // Pages for signed-in visitors load their data in the browser, never on the server.
  app.locals.signedIn = (req) => {
    const session = sessions.get(parseCookie(req.get('cookie') || '')[name]);
    return !!session && session.until > now();
  };
  app.use(
    '/api',
    (req, res, next) => {
      res.setHeader('Cache-Control', 'private, no-store');
      const expected = origin ?? 'http://' + req.headers.host;
      const site = req.get('sec-fetch-site');
      if (site && site !== 'same-origin')
        return res.status(403).json({ detail: 'Open this action from EvalAI.' });
      const image =
        req.method === 'GET' &&
        cover.test(req.originalUrl) &&
        req.get('sec-fetch-site') === 'same-origin' &&
        req.get('sec-fetch-dest') === 'image';
      if (
        (req.get('x-evalai-request') !== 'web' && !image) ||
        (!['GET', 'HEAD'].includes(req.method) && req.get('origin') !== expected)
      ) {
        return res.status(403).json({ detail: 'Open this action from EvalAI.' });
      }
      const url = new URL(req.originalUrl, target);
      if (url.origin !== target.origin || url.pathname !== req.originalUrl.split('?')[0])
        return res.status(404).json({ detail: 'Unknown resource.' });
      const multipart = req.is('multipart/form-data');
      const status = validateRoute(url, req.method, multipart);
      if (status) return res.status(status).json({ detail: 'Unsupported request.' });
      const length = Number(req.get('content-length') || 0);
      if (req.get('transfer-encoding'))
        return res.status(411).json({ detail: 'A content length is required.' });
      if (
        req.get('content-encoding') ||
        (length > 0 && ((!multipart && !req.is('application/json')) || req.method === 'GET'))
      ) {
        return res.status(415).json({ detail: 'Unsupported request body.' });
      }
      // Allow the original 400 MiB upload plus multipart framing and metadata.
      const maximum = multipart ? 410 : 2;
      if (length > maximum * 1024 * 1024)
        return res.status(413).json({ detail: 'The maximum size is ' + maximum + ' MB.' });
      res.locals.url = url;
      next();
    },
    async (req, res) => {
      const url = res.locals.url;
      const path = url.pathname;
      const id = parseCookie(req.get('cookie') || '')[name];
      const current = sessions.get(id);
      if (current && current.until <= now()) sessions.delete(id);
      const readingSession = path === '/api/auth/session/';
      if (readingSession && !sessions.has(id)) return res.json(null);
      if (readingSession) url.pathname = '/api/auth/user/';
      if (path === '/api/auth/user/' && !sessions.has(id))
        return res.status(401).json({ detail: 'Sign in required.' });
      if (path === logout) {
        if (req.method !== 'POST') return res.sendStatus(405);
        sessions.delete(id);
        setCookie(res, '', 0);
        return res.json({ signedIn: false });
      }
      const refresh = path === '/api/accounts/user/refresh_auth_token';
      if (refresh && req.method !== 'POST') return res.sendStatus(405);
      const method = refresh ? 'GET' : req.method;
      const headers = { accept: 'application/json', ...address(req) };
      // The configured origin sets the scheme. Never trust a client-provided proxy header.
      if (secure) headers['x-forwarded-proto'] = 'https';
      if (sessions.has(id) && path !== login) headers.authorization = 'Token ' + current.token;
      const hasBody = method !== 'GET' && Number(req.get('content-length')) > 0;
      if (hasBody) {
        headers['content-type'] = req.get('content-type');
        headers['content-length'] = req.get('content-length');
      }
      const client = new AbortController();
      res.on('close', () => {
        if (!res.writableEnded) client.abort();
      });
      const response = await forward(
        url,
        {
          method,
          headers,
          redirect: 'manual',
          signal: AbortSignal.any([client.signal, AbortSignal.timeout(120000)]),
          body: hasBody ? req : undefined,
          duplex: 'half',
        },
        req.method === 'GET' && safeRead.test(path),
      );
      if (response.status === 401 && current && path !== login) {
        sessions.delete(id);
        setCookie(res, '', 0);
        if (readingSession) {
          await response.body?.cancel();
          return res.json(null);
        }
      }
      if (response.status >= 300 && response.status < 400) {
        await response.body?.cancel();
        return res.status(502).json({ detail: 'Unexpected redirect from Django.' });
      }
      if (
        response.status === 204 ||
        (response.ok && response.headers.get('content-length') === '0')
      )
        return res.sendStatus(204);
      if (response.ok && refresh) {
        await response.body?.cancel();
        return res.json({ refreshed: true });
      }
      if (
        response.ok &&
        /^\/api\/next\/challenges\/\d+\/entries\/\d+\/files\/[a-z_]+\/$/.test(path) &&
        response.headers.get('content-type') === 'application/octet-stream'
      ) {
        const disposition = response.headers.get('content-disposition') || '';
        const attachment = /^attachment; filename="submission-\d+-[a-z_]+\.[a-z0-9]+"$/.test(
          disposition,
        )
          ? disposition
          : 'attachment';
        res.setHeader('content-disposition', attachment);
        res.setHeader('content-type', 'application/octet-stream');
        res.setHeader('X-Content-Type-Options', 'nosniff');
        await pipeline(Readable.fromWeb(response.body), res);
        return;
      }
      if (
        response.ok &&
        cover.test(path) &&
        ['image/jpeg', 'image/png', 'image/webp'].includes(response.headers.get('content-type'))
      ) {
        res.setHeader('Content-Type', response.headers.get('content-type'));
        res.setHeader('X-Content-Type-Options', 'nosniff');
        await pipeline(Readable.fromWeb(response.body), res);
        return;
      }
      if (response.status >= 500) {
        await response.body?.cancel();
        return res
          .status(502)
          .json({ detail: 'Django could not complete this request. Try again.' });
      }
      if (!response.headers.get('content-type')?.includes('application/json')) {
        await response.body?.cancel();
        return res
          .status(response.ok ? 502 : response.status)
          .json({ detail: 'This resource is unavailable.' });
      }
      const data = await response.json();
      if (path === login && response.ok) {
        if (!data.token || typeof data.token !== 'string') return res.sendStatus(502);
        sessions.delete(id);
        if (sessions.size >= maxSessions) {
          for (const [key, session] of sessions) if (session.until <= now()) sessions.delete(key);
          if (sessions.size >= maxSessions)
            return res.status(503).json({ detail: 'Sign-in capacity reached.' });
        }
        const sid = randomBytes(32).toString('base64url');
        sessions.set(sid, { token: data.token, until: now() + lifetime * 1000 });
        setCookie(res, sid, lifetime);
        return res.json({ signedIn: true });
      }
      if (path === '/api/auth/registration/' && response.ok)
        return res.status(response.status).json({ registered: true });
      return res.status(response.status).json(data);
    },
  );
  app.use('/api', (error, req, res, next) => {
    if (res.headersSent) return next(error);
    const tooLarge = error.type === 'entity.too.large';
    return res.status(tooLarge ? 413 : 502).json({
      detail: tooLarge
        ? 'Upload limit is 400 MB. Use the CLI for larger files.'
        : 'The EvalAI service is unavailable. Please try again.',
    });
  });
  return app;
}
