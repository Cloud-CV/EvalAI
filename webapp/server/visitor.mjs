import { validateRoute } from './routes.mjs';

// Lists shared by every public page. Challenge details are always read fresh, so
// a challenge that a host has just made private is never served from memory.
const shared = /^\/api\/(?:next\/(?:catalog\/(?:featured\/)?|index\/)|web\/team\/)$/;

/** Read what a signed-out visitor can see. These requests never carry a session. */
export function createPublicReader({
  target,
  secure = false,
  ttl = 10_000,
  timeout = 10_000,
  now = Date.now,
}) {
  const recent = new Map();
  async function load(url, client) {
    const response = await fetch(url, {
      redirect: 'manual',
      headers: {
        accept: 'application/json',
        ...(secure ? { 'x-forwarded-proto': 'https' } : {}),
        ...client,
      },
      signal: AbortSignal.timeout(timeout),
    });
    const json = response.headers.get('content-type')?.includes('application/json');
    if (!json) await response.body?.cancel();
    return {
      status: response.ok && !json ? 502 : response.status,
      body: json ? await response.json() : null,
    };
  }
  return async function read(path, client = {}) {
    const url = new URL('/api/' + path, target);
    if (url.origin !== target.origin || validateRoute(url, 'GET', false))
      return { status: 404, body: null };
    if (!shared.test(url.pathname)) return load(url, client);
    const saved = recent.get(url.href);
    if (saved && saved.until > now()) return saved.result;
    for (const [key, entry] of recent) if (entry.until <= now()) recent.delete(key);
    const result = load(url, client);
    recent.set(url.href, { result, until: now() + ttl });
    const forget = () => recent.delete(url.href);
    result.then((r) => r.status === 200 || forget(), forget);
    return result;
  };
}
