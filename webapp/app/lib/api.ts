import { useQuery, QueryClient } from '@tanstack/react-query';
import { z } from 'zod';

// Validate sessions without probing for dynamic code execution under our script policy.
z.config({ jitless: true });

export const createCache = () =>
  new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 20_000, refetchOnWindowFocus: true } },
  });
/** The browser's cache. On the server each request creates its own, so visitors never share data. */
export const cache = createCache();
export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public fields?: unknown,
  ) {
    super(message);
  }
}
function message(body: unknown): string {
  if (typeof body === 'string') return body;
  if (!body || typeof body !== 'object') return '';
  if (Array.isArray(body)) return body.map(message).filter(Boolean).join(' ');
  return Object.entries(body)
    .map(([k, v]) => {
      const t = message(v);
      return t && !['error', 'detail', 'message', 'non_field_errors'].includes(k)
        ? k.replaceAll('_', ' ') + ': ' + t
        : t;
    })
    .filter(Boolean)
    .join(' ');
}
type Method = 'POST' | 'DELETE' | 'PUT' | 'PATCH' | 'GET';
export async function request<T = unknown>(
  path: string,
  method: Method = 'GET',
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const multi = body instanceof FormData;
  const response = await fetch('/api/' + path, {
    method,
    signal,
    credentials: 'same-origin',
    redirect: 'error',
    headers: {
      'X-EvalAI-Request': 'web',
      ...(body !== undefined && !multi ? { 'Content-Type': 'application/json' } : {}),
    },
    body: multi ? body : JSON.stringify(body),
  });
  const data: unknown = response.status === 204 ? null : await response.json().catch(() => null);
  if (!response.ok) {
    if (response.status === 401 && path !== 'auth/session/' && path !== 'auth/login/')
      forgetSession();
    throw new ApiError(
      response.status,
      message(data) || 'Could not complete the request. Please try again.',
      data,
    );
  }
  return data as T;
}
type Listing<T> = { count?: number; next?: string | null; results: T[] } | T[];
export async function allPages<T>(
  path: string,
  signal?: AbortSignal,
  read: (path: string) => Promise<Listing<T>> = (next) => request(next, 'GET', undefined, signal),
): Promise<T[]> {
  const out: T[] = [];
  let next = path;
  const seen = new Set<string>();
  for (;;) {
    const page = await read(next);
    if (Array.isArray(page)) return [...out, ...page];
    if (!Array.isArray(page?.results)) throw new Error('Unexpected list format from EvalAI.');
    out.push(...page.results);
    if (!page.next || !page.results.length) return out;
    const query = new URL(page.next, 'http://django').searchParams;
    const pageNumber = query.get('page'),
      offset = query.get('offset');
    const field = pageNumber ? 'page' : 'offset',
      value = pageNumber || offset;
    if (!value || !/^\d+$/.test(value) || seen.has(value))
      throw new Error('Invalid pagination response');
    seen.add(value);
    next = path + (path.includes('?') ? '&' : '?') + field + '=' + value;
  }
}
export function useResource<T>(path: string, enabled = true) {
  return useQuery({
    queryKey: [path],
    queryFn: ({ signal }) => request<T>(path, 'GET', undefined, signal),
    enabled,
  });
}
export function useList<T>(path: string, enabled = true) {
  return useQuery({
    queryKey: ['list', path],
    queryFn: ({ signal }) => allPages<T>(path, signal),
    enabled,
  });
}
const profile = z.object({
  pk: z.number(),
  username: z.string(),
  first_name: z.string(),
  last_name: z.string(),
  email: z.string(),
  affiliation: z.string().nullish(),
  github_url: z.string().nullish(),
  linkedin_url: z.string().nullish(),
  google_scholar_url: z.string().nullish(),
  address_street: z.string().nullish(),
  address_city: z.string().nullish(),
  address_state: z.string().nullish(),
  address_country: z.string().nullish(),
  university: z.string().nullish(),
  email_bounced: z.boolean(),
  is_profile_complete: z.boolean(),
  is_profile_fields_locked: z.boolean(),
});
export type Profile = z.infer<typeof profile>;
export async function currentUser(signal?: AbortSignal) {
  try {
    return profile.nullable().parse(await request('auth/session/', 'GET', undefined, signal));
  } catch (e) {
    if (e instanceof ApiError && e.status === 401) return null;
    throw e;
  }
}
export const useSession = () =>
  useQuery({ queryKey: ['session'], queryFn: ({ signal }) => currentUser(signal) });
// Never put credentials or personal data in cross-tab messages.
const channel =
  typeof window !== 'undefined' && 'BroadcastChannel' in window
    ? new BroadcastChannel('evalai.session.v1')
    : null;
export function watchSession() {
  const reload = () => {
    cache.clear();
    window.location.reload();
  };
  const restore = (event: PageTransitionEvent) => {
    if (event.persisted) reload();
  };
  channel?.addEventListener('message', reload);
  window.addEventListener('pageshow', restore);
  return () => {
    channel?.removeEventListener('message', reload);
    window.removeEventListener('pageshow', restore);
  };
}
export function switchSession(user: Profile | null) {
  cache.clear();
  cache.setQueryData(['session'], user);
  channel?.postMessage('session changed');
}
export function forgetSession() {
  switchSession(null);
}
export const catalogPath = '/web/challenges/list';
/** The featured address shows the same challenge in a simpler layout. Link to it only from there. */
export function challengePath(id: number | string, page = 'overview', featured = false) {
  return (featured ? '/featured-challenges/' : '/web/challenges/challenge-page/') + id + '/' + page;
}
export function localPath(url: string | null, fallback = catalogPath) {
  if (
    !url ||
    !/^\/(web\/|featured-challenges\/|accept-invitation\/)/.test(url) ||
    /[\\\p{Cc}]/u.test(url)
  )
    return fallback;
  return url;
}
export function httpLink(value: string | null | undefined) {
  try {
    const u = new URL(value ?? '');
    if (['https:', 'http:'].includes(u.protocol) && !u.username && !u.password) return u.toString();
  } catch {
    return undefined;
  }
}
export function errorText(e: unknown) {
  return e instanceof ApiError
    ? e.message
    : 'The service could not complete the request. Try again.';
}
export const docs = 'https://evalai.readthedocs.io/en/latest/';
export function endPrivateSession(path: '/auth/login') {
  // Exit the authenticated document without preserving a password or deactivation form as a sign-in destination.
  cache.clear();
  channel?.postMessage('session changed');
  window.location.replace(path);
}
