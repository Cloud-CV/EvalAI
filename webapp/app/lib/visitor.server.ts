import { dehydrate, type QueryClient } from '@tanstack/react-query';
import { createContext, data, type LoaderFunctionArgs } from 'react-router';
import type { ReportingSettings } from '../ui/reporting';
import { ApiError, createCache } from './api';

type Visitor = {
  origin: string;
  /** Without a session. A signed-in visitor's page loads its data in the browser instead. */
  guest: boolean;
  nonce?: string;
  reporting: ReportingSettings;
  read: (path: string) => Promise<{ status: number; body: unknown }>;
};
export const visitor = createContext<Visitor>();

export type Read = <T>(path: string) => Promise<T>;
/** Run a public page's reads with an empty cache that belongs to this request alone. */
export async function prefetch<T extends object | void>(
  context: LoaderFunctionArgs['context'],
  load: (read: Read, cache: QueryClient) => Promise<T>,
) {
  const { guest, read } = context.get(visitor);
  if (!guest) return null;
  const cache = createCache();
  try {
    const page = await load(async <T>(path: string) => {
      const { status, body } = await read(path);
      if (status !== 200) throw new ApiError(status, 'Unavailable', body);
      return body as T;
    }, cache);
    return { ...page, state: dehydrate(cache) };
  } catch (error) {
    // The browser retries and explains the problem. Crawlers only need the status.
    const missing = error instanceof ApiError && [404, 406].includes(error.status);
    if (!missing) console.error(error);
    return data(null, { status: missing ? 404 : 503 });
  }
}
