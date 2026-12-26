import { Readable } from 'node:stream';
import { pipeline } from 'node:stream/promises';
import express from 'express';

const catalog = '/web/challenges/list';
const information = ['/about', '/team', '/get-involved', '/contact', '/privacy-policy'];
const pages = new Set(['/', ...information]);
const challenge =
  /^\/(?:web\/challenges\/challenge-page|featured-challenges)\/[1-9]\d{0,9}(?:\/(?:overview|evaluation|phases|prizes|sponsors|leaderboard(?:\/\d+(?:\/[^/]+)?)?))?$/;

/** Everything else, such as sign-in, account pages and filtered lists, stays out of search. */
export function indexable(path, params = new URLSearchParams()) {
  const page = path.replace(/(.)\/$/, '$1');
  if (page === catalog) return [...params.keys()].every((key) => key === 'page');
  return pages.has(page) || challenge.test(page);
}

const escape = (text) => text.replace(/[&<>"']/g, (c) => '&#' + c.charCodeAt(0) + ';');

export function sitemap(origin, ids) {
  const paths = [
    ...pages,
    catalog,
    ...ids.map((id) => '/web/challenges/challenge-page/' + id + '/overview'),
  ];
  return (
    '<?xml version="1.0" encoding="UTF-8"?>\n' +
    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' +
    paths.map((path) => '<url><loc>' + escape(origin + path) + '</loc></url>\n').join('') +
    '</urlset>\n'
  );
}

async function publicIds(read, client) {
  const ids = [];
  // The limit only stops a faulty upstream from paging forever.
  for (let page = 1; page <= 200; page++) {
    const { status, body } = await read(
      'next/catalog/' + (page > 1 ? '?page=' + page : ''),
      client,
    );
    if (status !== 200 || !Array.isArray(body?.results)) throw Error('Catalog unavailable');
    ids.push(...body.results.map((row) => row.id).filter(Number.isSafeInteger));
    if (!body.next || !body.results.length) break;
  }
  return ids;
}

/** Addresses that only crawlers, link previews and old links use. */
export function createSearchRoutes({ origin, read, target, client = () => ({}) }) {
  const app = express.Router();
  app.get('/robots.txt', (req, res) => {
    // Leave /api/ open. A crawler that runs the page needs it to render a challenge.
    res.type('text/plain').send('User-agent: *\nAllow: /\n\nSitemap: ' + origin + '/sitemap.xml\n');
  });
  app.get('/sitemap.xml', async (req, res) => {
    try {
      res.type('application/xml').send(sitemap(origin, await publicIds(read, client(req))));
    } catch {
      res.status(503).set('Retry-After', '120').type('text/plain').send('Try again soon.');
    }
  });
  // The original nginx configuration redirected these frontend v2 addresses.
  app.get('/challenge/{*rest}', (req, res) => {
    res.redirect(
      301,
      '/web/challenges/challenge-page/' + req.originalUrl.slice('/challenge/'.length),
    );
  });
  // Link previews cannot send the headers that the browser API requires.
  app.get('/covers/:id', async (req, res) => {
    if (!/^[1-9]\d{0,9}$/.test(req.params.id)) return res.sendStatus(404);
    try {
      // Without a usable image of its own, a challenge gets a card with its title.
      for (const kind of ['cover', 'card']) {
        const image = await fetch(
          new URL('/api/next/challenges/' + req.params.id + '/' + kind + '/', target),
          { headers: client(req), redirect: 'manual', signal: AbortSignal.timeout(10_000) },
        );
        const type = image.headers.get('content-type');
        if (!image.ok || !['image/jpeg', 'image/png', 'image/webp'].includes(type)) {
          await image.body?.cancel();
          continue;
        }
        res.set({
          'Content-Type': type,
          'Cache-Control': 'public, max-age=300',
          'Cross-Origin-Resource-Policy': 'cross-origin',
        });
        return await pipeline(Readable.fromWeb(image.body), res);
      }
      res.sendStatus(404);
    } catch {
      if (!res.headersSent) res.sendStatus(502);
    }
  });
  return app;
}
